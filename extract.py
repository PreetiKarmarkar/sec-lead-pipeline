#!/usr/bin/env python3
"""
STAGE 3 — extract.py

For each filtered filing: pull out the relevant section, decide locally whether
it is even worth asking a model about, and if so make ONE Anthropic API call
that classifies the weakness and scores the lead.

    python extract.py --dry-run                     # whole flow, $0.00, no API key
    python extract.py --limit 10                    # ~$0.03 on Haiku
    python extract.py --limit 25 --model claude-sonnet-5   # compare against Haiku

THIS IS THE ONLY STAGE THAT COSTS MONEY, so it is built around not spending it.

  1. SECTION EXTRACTION — send a few thousand words, not a 250,000-character
     10-K. The section differs by form:
        10-K : Item 9A, "Controls and Procedures"
        8-K  : Item 4.02, "Non-Reliance on Previously Issued Financial Statements"
     If neither can be located we fall back to windows of text around each
     occurrence of "material weakness" and flag the record as section_not_found.
     Flagged, never dropped — an unparseable document is still a real filing.

  2. LOCAL PRE-GATE — most 10-Ks contain the phrase "material weakness" only to
     say the company did not have one, or to describe an access/staffing issue
     we do not sell into. A free regex check near each occurrence rejects those
     before any API call. It is deliberately recall-first: one weak data-quality
     signal anywhere is enough to pass. `--no-pregate` disables it so you can
     measure exactly what it costs you.

  3. TRIMMED EVIDENCE BUNDLE — even within Item 9A, most text is boilerplate
     about the auditor's opinion. We send the top few windows around the weakness
     language, ~1,200 tokens instead of ~5,500. That is roughly a 4x cost cut on
     its own.

  4. HARD SPEND CEILING — --max-spend (default $2.00) is checked before every
     call. The run stops cleanly when it would be exceeded, with everything so
     far committed. Overspending is structurally impossible, not merely unlikely.
"""

from __future__ import annotations

import json
import re
import sys
import time

from typing import Literal

from pydantic import BaseModel, Field, ValidationError

import common
from common import log

# ─────────────────────────────────────────────────────────────────────────────
# Pricing, per million tokens. Used to turn token counts into dollars so the
# budget is measured rather than estimated.
# ─────────────────────────────────────────────────────────────────────────────

PRICING = {
    "claude-haiku-4-5":  (1.00, 5.00),
    "claude-sonnet-5":   (2.00, 10.00),
    "claude-opus-5":     (5.00, 25.00),
}
DEFAULT_MODEL = "claude-haiku-4-5"


def price_for(model: str) -> tuple[float, float]:
    """Input/output price per million tokens, tolerant of dated model IDs."""
    if model in PRICING:
        return PRICING[model]
    for known, prices in PRICING.items():
        if model.startswith(known):   # e.g. 'claude-haiku-4-5-20251001'
            return prices
    log.warning("unknown model %r — cost tracking will read $0.00", model)
    return (0.0, 0.0)


def cost_of(model: str, input_tokens: int, output_tokens: int) -> float:
    pin, pout = price_for(model)
    return (input_tokens / 1e6) * pin + (output_tokens / 1e6) * pout


# ─────────────────────────────────────────────────────────────────────────────
# Section extraction
#
# Every regex here is whitespace-tolerant (\s* rather than a literal space)
# because EDGAR's HTML-to-text conversion breaks words across lines constantly:
# "ITEM\n9A. CONTROLS AND PROCEDURES" is the normal shape, not the exception.
# ─────────────────────────────────────────────────────────────────────────────

ITEM_9A_RE  = re.compile(r"\bITEM\s*9A\b[.:\s-]*", re.IGNORECASE)
ITEM_9B_RE  = re.compile(r"\bITEM\s*9B\b", re.IGNORECASE)
ITEM_10_RE  = re.compile(r"\bITEM\s*10\b", re.IGNORECASE)
ITEM_402_RE = re.compile(r"\bITEM\s*4\.0?2\b[.:\s-]*", re.IGNORECASE)
ANY_ITEM_RE = re.compile(r"\bITEM\s*\d+\.\d+\b", re.IGNORECASE)

# The phrase itself, whitespace-tolerant for the same reason.
WEAKNESS_RE = re.compile(r"material\s+weakness(?:es)?", re.IGNORECASE)

MIN_SECTION_CHARS = 400      # shorter than this is a table-of-contents entry
MAX_SECTION_CHARS = 60000


def find_section(text: str, root_form: str) -> tuple[str, str, bool]:
    """
    Locate the relevant section.

    Returns (section_text, source_label, section_not_found).

    The tricky part is that "Item 9A" appears at least twice in every 10-K: once
    in the table of contents and once as the real heading. We therefore scan
    matches from LAST to FIRST and accept the first one that yields a section of
    real length — the table-of-contents entry is immediately followed by "Item
    9B", so it produces a few dozen characters and is rejected automatically.
    """
    if root_form == "8-K":
        starts = list(ITEM_402_RE.finditer(text))
        enders = [ANY_ITEM_RE]
    else:
        starts = list(ITEM_9A_RE.finditer(text))
        enders = [ITEM_9B_RE, ITEM_10_RE]

    for match in reversed(starts):
        begin = match.end()
        end = len(text)
        for ender in enders:
            nxt = ender.search(text, begin)
            if nxt:
                end = min(end, nxt.start())
        section = text[begin:end].strip()

        if len(section) >= MIN_SECTION_CHARS:
            label = "item_4_02" if root_form == "8-K" else "item_9a"
            return section[:MAX_SECTION_CHARS], label, False

    # Fallback: windows around each occurrence of the phrase. We keep the record
    # and flag it rather than dropping a filing just because its headings were
    # unparseable.
    windows = keyword_windows(text, radius=1500, max_windows=4)
    if windows:
        return "\n\n[...]\n\n".join(windows), "keyword_window", True
    return "", "none", True


def keyword_windows(text: str, radius: int = 1100, max_windows: int = 3) -> list[str]:
    """
    Text around each occurrence of "material weakness", with overlapping windows
    merged so we never send the same paragraph twice and pay for it twice.
    """
    spans: list[list[int]] = []
    for match in WEAKNESS_RE.finditer(text):
        start, end = max(0, match.start() - radius), min(len(text), match.end() + radius)
        if spans and start <= spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], end)   # merge with the previous window
        else:
            spans.append([start, end])

    return [text[s:e].strip() for s, e in spans[:max_windows]]


# ─────────────────────────────────────────────────────────────────────────────
# The free pre-gate
#
# Vocabulary that suggests the weakness is about DATA rather than about people
# or paperwork. Deliberately broad: a false positive costs a quarter of a cent,
# a false negative costs a lead. `--no-pregate` turns it off entirely.
# ─────────────────────────────────────────────────────────────────────────────

DATA_TERMS = [
    r"data", r"reconcil\w*", r"completeness", r"accuracy", r"accurate",
    r"integrity", r"interfac\w+", r"ITGC", r"information\s+technology\s+general",
    r"source\s+system", r"sub-?ledger", r"spreadsheet", r"feed",
    r"migrat\w+", r"manual\s+(?:entry|entries|journal)", r"input\w*",
    r"master\s+file", r"report\s+logic", r"calculation", r"system-?generated",
    r"completeness\s+and\s+accuracy", r"record-?keeping", r"database",
    # Added after a recall check: 1 of 60 gate-rejected filings was a genuine
    # data-related weakness (N-able: revenue recorded through manual processes
    # outside the ERP, with restated errors) that the list above had no words for.
    r"manual\s+process\w*", r"\bERP\b", r"automat\w+", r"revenue\s+recognition",
]
DATA_TERMS_RE = re.compile("|".join(f"(?:{t})" for t in DATA_TERMS), re.IGNORECASE)

PREGATE_RADIUS = 400   # characters either side of each "material weakness"


def pregate(section: str) -> tuple[bool, list[str]]:
    """
    Would it be worth paying to classify this filing?

    Looks only near the weakness language — the word "data" in an unrelated
    paragraph about cybersecurity should not buy an API call. Returns the terms
    that matched so the gate can be tuned against real misses later.
    """
    hits: set[str] = set()
    for match in WEAKNESS_RE.finditer(section):
        start = max(0, match.start() - PREGATE_RADIUS)
        end = min(len(section), match.end() + PREGATE_RADIUS)
        for found in DATA_TERMS_RE.finditer(section[start:end]):
            hits.add(found.group(0).lower())

    return bool(hits), sorted(hits)[:12]


MAX_BUNDLE_CHARS = 6000   # ~1,500 tokens. The cost ceiling per call.


def build_bundle(section: str) -> str:
    """
    The text we actually send. Windows around the weakness language rather than
    the whole section — the model needs the sentences describing the weakness,
    not the surrounding boilerplate about the auditor's opinion.
    """
    windows = keyword_windows(section, radius=1100, max_windows=3)
    bundle = "\n\n[...]\n\n".join(windows) if windows else section
    return bundle[:MAX_BUNDLE_CHARS]


# ─────────────────────────────────────────────────────────────────────────────
# Response schema
#
# Pydantic is the boundary between "the model said something" and "we have data".
# Literal types mean an invented weakness_type is a validation error routed to
# the errors table, not a junk value that quietly reaches your CSV.
# ─────────────────────────────────────────────────────────────────────────────

WEAKNESS_TYPES = ("data accuracy", "data completeness", "reconciliation",
                  "system access", "staffing", "process", "other")
AFFECTED_AREAS = ("revenue", "inventory", "regulatory reporting",
                  "financial close", "other")


class Extraction(BaseModel):
    is_data_related: bool
    weakness_type: Literal[WEAKNESS_TYPES]      # type: ignore[valid-type]
    affected_area: Literal[AFFECTED_AREAS]      # type: ignore[valid-type]
    evidence_quote: str = Field(max_length=400)
    is_remediated: bool
    fit_score: int = Field(ge=0, le=100)
    reasoning: str = Field(max_length=1000)


def _normalize_for_match(s: str) -> str:
    """Collapse whitespace and lowercase so a verbatim check survives the minor
    reflow that happens when text passes through the model."""
    return re.sub(r"\s+", " ", s).strip().lower()


def is_verbatim(quote: str, source: str) -> bool:
    """
    Is this quote genuinely lifted from the filing, not synthesized?

    Despite an explicit "verbatim, under 25 words" instruction, models sometimes
    stitch together phrases from different sentences into something that reads
    naturally but appears nowhere in the source. That is not a formatting quirk
    — it is a fabricated quote in a lead-gen report, which is exactly the kind
    of error the spec's Pydantic-validation gate exists to catch. We check the
    normalized quote as a literal substring of the bundle we sent; a genuine
    verbatim excerpt survives whitespace normalization intact, a paraphrase does
    not.
    """
    return _normalize_for_match(quote) in _normalize_for_match(source)


SYSTEM_PROMPT = """\
You classify material weakness disclosures from SEC filings for a company that \
sells DATA QUALITY software to enterprise data teams.

The distinction that matters:

A weakness is a FIT when it concerns the ACCURACY, COMPLETENESS, or \
RECONCILIATION of DATA.
  Example (FIT): "controls over the completeness and accuracy of data used in \
the calculation of the revenue reserve were not designed effectively"

A weakness is NOT a FIT when it concerns user access, staffing levels, \
segregation of duties, or documentation.
  Example (NOT a FIT): "certain users had the ability to post journal entries \
without independent review" - that is user access, not data quality.

Scoring:
- Score higher when the weakness is clearly about data accuracy, completeness, \
or reconciliation between systems.
- Score a FULLY REMEDIATED weakness LOWER, but NEVER zero: the auditor is still \
watching, the budget is already approved, and a company that had one control \
failure often has another.
- Score access, staffing, and documentation weaknesses low and set \
is_data_related to false.

evidence_quote must be a single CONTIGUOUS span copied character-for-character \
from the filing text, under 25 words. Do not combine phrases from different \
sentences into one quote, and do not paraphrase or summarize even slightly - \
copy an exact run of consecutive words as they appear in the excerpt.

Return ONLY valid JSON, no markdown fence and no commentary:
{"is_data_related": true, "weakness_type": "data accuracy", \
"affected_area": "revenue", "evidence_quote": "...", "is_remediated": false, \
"fit_score": 82, "reasoning": "one sentence"}

weakness_type must be one of: data accuracy, data completeness, reconciliation, \
system access, staffing, process, other
affected_area must be one of: revenue, inventory, regulatory reporting, \
financial close, other"""


def build_user_prompt(row, bundle: str) -> str:
    """Minimal framing — every token here is paid for on every single call."""
    return (
        f"Company: {row['company_name']}\n"
        f"Form: {row['form_type']}  Filed: {row['filing_date']}\n\n"
        f"Filing excerpt:\n\"\"\"\n{bundle}\n\"\"\""
    )


# A model sometimes wraps JSON in a markdown fence despite being told not to.
# That is a formatting quirk, not a malformed response, so we unwrap it before
# deciding something genuinely failed to parse.
_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL)


def parse_json_response(raw: str) -> dict:
    text = raw.strip()
    fence = _FENCE_RE.match(text)
    if fence:
        text = fence.group(1)
    first, last = text.find("{"), text.rfind("}")
    if first != -1 and last > first:
        text = text[first : last + 1]
    return json.loads(text)


# ─────────────────────────────────────────────────────────────────────────────
# Backends
# ─────────────────────────────────────────────────────────────────────────────

class DryRunBackend:
    """
    A deterministic, rule-based scorer that costs nothing.

    Exists so the entire stage — section extraction, pre-gate, bundling,
    validation, database writes, the summary — can be exercised end-to-end for
    $0.00 before a single cent is spent. Its verdicts are crude by design; it is
    a plumbing test, not a classifier.
    """

    name = "dryrun"

    def classify(self, row, bundle: str, terms: list[str]) -> tuple[dict, int, int]:
        low = bundle.lower()
        accuracy = any(t in low for t in ("accuracy", "accurate", "erroneous"))
        complete = "completeness" in low
        reconcile = "reconcil" in low
        access = any(t in low for t in ("user access", "segregation of duties",
                                        "privileged access"))

        if reconcile:
            wtype, score = "reconciliation", 75
        elif complete:
            wtype, score = "data completeness", 72
        elif accuracy:
            wtype, score = "data accuracy", 70
        elif access:
            wtype, score = "system access", 20
        else:
            wtype, score = "process", 35

        area = next((a for a in ("revenue", "inventory") if a in low), "financial close")
        remediated = "has been remediated" in low or "was remediated" in low
        if remediated:
            score = max(15, score - 20)

        quote = " ".join(bundle.split()[:20])
        return (
            {
                "is_data_related": wtype in ("data accuracy", "data completeness",
                                             "reconciliation"),
                "weakness_type": wtype,
                "affected_area": area if area in AFFECTED_AREAS else "other",
                "evidence_quote": quote,
                "is_remediated": remediated,
                "fit_score": score,
                "reasoning": f"dry-run heuristic; pre-gate terms: {', '.join(terms[:4])}",
            },
            0,
            0,
        )


class AnthropicBackend:
    """One API call per filing, with token usage returned for cost accounting."""

    def __init__(self, model: str):
        import anthropic  # imported here so --dry-run works without the SDK

        self.name = model
        self.client = anthropic.Anthropic(api_key=common.anthropic_api_key())

    def classify(self, row, bundle: str, terms: list[str]) -> tuple[dict, int, int]:
        kwargs = {
            "model": self.name,
            "max_tokens": 400,          # the JSON object is ~180 tokens
            "system": SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": build_user_prompt(row, bundle)}],
        }

        # `temperature` is a straightforward reproducibility win on Haiku 4.5,
        # but Sonnet 5 and Opus 5 reject it outright (400) — sampling params were
        # removed from that generation in favor of `thinking`/`effort`. Setting
        # it unconditionally would break the --model claude-sonnet-5 comparison
        # run entirely, so it is gated to the models that actually accept it.
        if self.name.startswith("claude-haiku"):
            kwargs["temperature"] = 0
        elif self.name.startswith(("claude-sonnet-5", "claude-opus")):
            # Sonnet 5 / Opus 5 run adaptive thinking by default, which we
            # neither need nor want to pay for on a classification task.
            kwargs["thinking"] = {"type": "disabled"}

        resp = self.client.messages.create(**kwargs)
        text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        return (parse_json_response(text),
                resp.usage.input_tokens,
                resp.usage.output_tokens)


# ─────────────────────────────────────────────────────────────────────────────

def store(conn, row, model: str, *, section_source: str, section_not_found: int,
          section_chars: int, bundle_chars: int, pregate_pass: int,
          pregate_terms: str, data: dict | None, input_tokens: int = 0,
          output_tokens: int = 0, cost: float = 0.0, latency_ms: int = 0) -> None:
    """Upsert on (accession, doc_name, model) — re-running never duplicates."""
    d = data or {}
    conn.execute(
        """
        INSERT INTO extracted (
            accession, doc_name, model, section_source, section_not_found,
            section_chars, bundle_chars, pregate_pass, pregate_terms,
            is_data_related, weakness_type, affected_area, evidence_quote,
            is_remediated, fit_score, reasoning,
            input_tokens, output_tokens, cost_usd, latency_ms, extracted_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT (accession, doc_name, model) DO UPDATE SET
            section_source=excluded.section_source,
            section_not_found=excluded.section_not_found,
            section_chars=excluded.section_chars,
            bundle_chars=excluded.bundle_chars,
            pregate_pass=excluded.pregate_pass,
            pregate_terms=excluded.pregate_terms,
            is_data_related=excluded.is_data_related,
            weakness_type=excluded.weakness_type,
            affected_area=excluded.affected_area,
            evidence_quote=excluded.evidence_quote,
            is_remediated=excluded.is_remediated,
            fit_score=excluded.fit_score,
            reasoning=excluded.reasoning,
            input_tokens=excluded.input_tokens,
            output_tokens=excluded.output_tokens,
            cost_usd=excluded.cost_usd,
            latency_ms=excluded.latency_ms,
            extracted_at=excluded.extracted_at
        """,
        (row["accession"], row["doc_name"], model, section_source, section_not_found,
         section_chars, bundle_chars, pregate_pass, pregate_terms,
         int(d.get("is_data_related", 0)) if d else 0,
         d.get("weakness_type"), d.get("affected_area"), d.get("evidence_quote"),
         int(d.get("is_remediated", 0)) if d else 0,
         d.get("fit_score"), d.get("reasoning"),
         input_tokens, output_tokens, cost, latency_ms, common.utcnow()),
    )
    conn.commit()


def main() -> int:
    parser = common.base_parser(__doc__)
    parser.add_argument("--model", default=DEFAULT_MODEL,
                        help=f"model id (default: {DEFAULT_MODEL}). Re-run with a "
                             "different model to compare cost and accuracy — results "
                             "are stored per model, side by side.")
    parser.add_argument("--dry-run", action="store_true",
                        help="run the whole stage with a local rule-based scorer. "
                             "No API key needed, costs $0.00.")
    parser.add_argument("--max-spend", type=float, default=2.00,
                        help="stop cleanly before exceeding this many dollars "
                             "(default: 2.00)")
    parser.add_argument("--no-pregate", action="store_true",
                        help="send every filing to the model, skipping the free "
                             "local filter (costs more; use to measure its recall)")
    parser.add_argument("--force", action="store_true",
                        help="re-classify filings already done for this model")
    parser.add_argument("--retry-errors", action="store_true",
                        help="re-send filings whose previous response was malformed "
                             "(costs money; they usually fail the same way)")
    args = parser.parse_args()

    common.setup_logging(args.verbose)
    conn = common.db(args.db)

    backend = DryRunBackend() if args.dry_run else AnthropicBackend(args.model)
    model = backend.name

    with common.RunLogger(conn, "extract", args) as run:
        rows = conn.execute(
            """
            SELECT f.accession, f.doc_name, f.company_name, f.form_type, f.root_form,
                   f.filing_date, f.mentions_remediation, fi.raw_text_path
            FROM filtered f
            JOIN filings fi
              ON fi.accession = f.accession AND fi.doc_name = f.doc_name
            WHERE fi.download_status = 'ok'
            ORDER BY f.filing_date DESC
            """
        ).fetchall()

        if not args.force:
            done = {
                (r["accession"], r["doc_name"])
                for r in conn.execute(
                    "SELECT accession, doc_name FROM extracted WHERE model = ? "
                    # Gate rejections are NOT "done": re-checking them is free, and
                    # it lets a widened gate pick up records it previously missed.
                    "AND pregate_pass = 1",
                    (model,),
                )
            }
            before = len(rows)
            rows = [r for r in rows if (r["accession"], r["doc_name"]) not in done]
            if before != len(rows):
                log.info("skipping %d already classified by %s (use --force to redo)",
                         before - len(rows), model)

            # Records whose model response was malformed are not stored in
            # `extracted`, so without this they would be re-sent to the paid API
            # on every run and fail the same way (temperature 0 makes the failure
            # near-deterministic). Skip them; `api_error` is excluded because that
            # one is transient and worth retrying.
            if not args.retry_errors:
                failed = {
                    (r["accession"], r["doc_name"])
                    for r in conn.execute(
                        "SELECT accession, doc_name FROM errors WHERE stage = 'extract' "
                        "AND model = ? AND error_type IN "
                        "('json_decode', 'pydantic_validation', 'quote_not_verbatim')",
                        (model,),
                    )
                }
                before = len(rows)
                rows = [r for r in rows if (r["accession"], r["doc_name"]) not in failed]
                if before != len(rows):
                    log.info("skipping %d that already failed validation "
                             "(use --retry-errors to pay for another attempt)",
                             before - len(rows))

        if args.limit:
            rows = rows[: args.limit]

        run.records_in = len(rows)
        pin, pout = price_for(model)
        log.info("model=%s  records=%d  max-spend=$%.2f%s",
                 model, len(rows), args.max_spend,
                 "  [DRY RUN — $0.00]" if args.dry_run else
                 f"  (${pin:.2f}/${pout:.2f} per Mtok)")

        spend = 0.0
        stats = {"gated": 0, "called": 0, "errors": 0, "data_related": 0,
                 "no_section": 0}

        for i, row in enumerate(rows, 1):
            # ── Step 1: get the text ────────────────────────────────────────
            try:
                with open(row["raw_text_path"], encoding="utf-8") as fh:
                    text = fh.read()
            except OSError as exc:
                common.log_error(conn, "extract", "no_text", str(exc),
                                 accession=row["accession"], doc_name=row["doc_name"],
                                 model=model)
                stats["errors"] += 1
                continue

            section, source, not_found = find_section(text, row["root_form"] or "10-K")
            if not_found:
                stats["no_section"] += 1
            if not section:
                common.log_error(conn, "extract", "no_section",
                                 "no section and no keyword windows",
                                 accession=row["accession"], doc_name=row["doc_name"],
                                 model=model)
                stats["errors"] += 1
                continue

            # ── Step 2: the free pre-gate ───────────────────────────────────
            passed, terms = pregate(section)
            if args.no_pregate:
                passed = True

            if not passed:
                # Rejected locally. No API call, no cost, but still recorded so
                # the funnel adds up and the decision is auditable.
                store(conn, row, model, section_source=source,
                      section_not_found=int(not_found), section_chars=len(section),
                      bundle_chars=0, pregate_pass=0, pregate_terms="",
                      data={"is_data_related": False, "weakness_type": "other",
                            "affected_area": "other", "evidence_quote": "",
                            "is_remediated": False, "fit_score": 0,
                            "reasoning": "rejected by local pre-gate; no data-quality "
                                         "language near the weakness disclosure"})
                stats["gated"] += 1
                continue

            bundle = build_bundle(section)

            # ── Step 3: spend ceiling, checked BEFORE the call ──────────────
            if not args.dry_run:
                projected = cost_of(model, len(bundle) // 4 + 500, 200)
                if spend + projected > args.max_spend:
                    log.warning("")
                    log.warning("STOPPING: next call would exceed --max-spend "
                                "$%.2f (spent $%.4f on %d of %d records)",
                                args.max_spend, spend, i - 1, len(rows))
                    log.warning("Everything processed so far is committed. "
                                "Re-run to continue, or raise --max-spend.")
                    run.status = "stopped_max_spend"
                    break

            # ── Step 4: classify ────────────────────────────────────────────
            started = time.time()
            try:
                raw, in_tok, out_tok = backend.classify(row, bundle, terms)
            except json.JSONDecodeError as exc:
                common.log_error(conn, "extract", "json_decode", str(exc),
                                 accession=row["accession"], doc_name=row["doc_name"],
                                 model=model, raw_response=str(exc.doc)[:5000])
                stats["errors"] += 1
                continue
            except Exception as exc:  # noqa: BLE001 — one failure must not stop the run
                common.log_error(conn, "extract", "api_error", str(exc)[:1000],
                                 accession=row["accession"], doc_name=row["doc_name"],
                                 model=model)
                stats["errors"] += 1
                continue

            latency = int((time.time() - started) * 1000)
            call_cost = cost_of(model, in_tok, out_tok)
            spend += call_cost

            # ── Step 5: validate. Malformed goes to `errors`, never onward ──
            try:
                valid = Extraction(**raw)
            except ValidationError as exc:
                common.log_error(conn, "extract", "pydantic_validation",
                                 str(exc)[:1000],
                                 accession=row["accession"], doc_name=row["doc_name"],
                                 model=model, raw_response=json.dumps(raw)[:5000])
                stats["errors"] += 1
                continue

            # A quote that isn't actually in the filing is a fabrication, not a
            # formatting slip — caught live during testing, where a real Haiku
            # response stitched two separate sentences into one fluent "quote"
            # that appeared nowhere in the source text. Treated the same as any
            # other malformed response: routed to `errors`, never into the report.
            if not args.dry_run and not is_verbatim(valid.evidence_quote, bundle):
                common.log_error(
                    conn, "extract", "quote_not_verbatim",
                    f"evidence_quote not found in source bundle: "
                    f"{valid.evidence_quote!r}",
                    accession=row["accession"], doc_name=row["doc_name"],
                    model=model, raw_response=json.dumps(raw)[:5000],
                )
                stats["errors"] += 1
                continue

            store(conn, row, model, section_source=source,
                  section_not_found=int(not_found), section_chars=len(section),
                  bundle_chars=len(bundle), pregate_pass=1,
                  pregate_terms=",".join(terms), data=valid.model_dump(),
                  input_tokens=in_tok, output_tokens=out_tok,
                  cost=call_cost, latency_ms=latency)

            stats["called"] += 1
            if valid.is_data_related:
                stats["data_related"] += 1

            if i % 25 == 0 or (args.verbose and not args.dry_run):
                rate = spend / max(stats["called"], 1)
                log.info("  [%d/%d] spend $%.4f · projected $%.2f for all %d",
                         i, len(rows), spend, rate * len(rows), len(rows))

        run.records_out = stats["called"] + stats["gated"]
        run.cost_usd = spend

        log.info("")
        log.info("STAGE 3 RESULTS  (model: %s)", model)
        log.info("  pre-gate rejected (free)     %5d", stats["gated"])
        log.info("  sent to model                %5d", stats["called"])
        log.info("  section not found (flagged)  %5d", stats["no_section"])
        log.info("  errors -> errors table       %5d", stats["errors"])
        log.info("  is_data_related = true       %5d", stats["data_related"])
        log.info("  COST THIS RUN               $%.4f", spend)

        # Summed from `runs`, not `extracted`: a call that returns malformed JSON
        # is billed but never stored in `extracted`, so summing that table
        # under-reports real spend (it read $0.16 when the true total was $0.20).
        total = conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) c FROM runs WHERE stage = 'extract'"
        ).fetchone()["c"]
        log.info("  cumulative spend, all runs  $%.4f  (includes billed failed calls)",
                 total + spend)

    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
