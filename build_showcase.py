#!/usr/bin/env python3
"""
build_showcase.py — turns the pipeline's real run into one self-contained web page.

    python build_showcase.py                 # writes prototype/index.html
    python build_showcase.py --out some.html

The page is ONE file with all data inlined as JSON: no server, no API keys, no
external libraries or fonts. Double-click it and it opens, online or offline.

Every number and example comes from the database. Nothing is typed in by hand,
and where the data does not support a claim (for instance, no lead needed human
review) the page says so rather than inventing an example.

PRIVACY, enforced at build time
  - Contacts appear as a job title plus first name and last initial ("Chief
    Financial Officer, Scott M."). Full names stay in the local routed_leads.csv.
  - No emails, phone numbers or LinkedIn URLs are ever written to the page. After
    the HTML is assembled it is scanned for them, and the build FAILS if any
    appear.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import common
import extract
import leads as leadlib
from common import log

STACK = ["Python", "SQLite", "SEC EDGAR", "Claude Haiku", "Claude Sonnet", "Clay", "Apollo"]


# ─── helpers ─────────────────────────────────────────────────────────────────

def short_name(name: str | None) -> str | None:
    """'Scott McKim' -> 'Scott M.'. Masked or missing names return None."""
    if not name or "*" in name:
        return None
    parts = name.split()
    if len(parts) < 2:
        return parts[0] if parts else None
    return f"{parts[0]} {parts[-1][0]}."


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def excerpt_around(conn, accession: str, doc_name: str, quote: str, root_form: str) -> dict:
    """
    The filing text the model actually saw, trimmed around its evidence quote, so
    the page can show 'this text -> this JSON'. Rebuilt from the saved filing with
    the same functions Stage 3 used; nothing is sent anywhere.
    """
    row = conn.execute("SELECT raw_text_path FROM filings WHERE accession=? AND doc_name=?",
                       (accession, doc_name)).fetchone()
    try:
        text = open(row["raw_text_path"], encoding="utf-8").read()
    except (OSError, TypeError):
        return {"before": "", "quote": quote, "after": ""}
    section, _, _ = extract.find_section(text, root_form or "10-K")
    bundle = norm(extract.build_bundle(section))
    i = bundle.lower().find(norm(quote).lower())
    if i < 0:
        return {"before": bundle[:420], "quote": "", "after": ""}
    q = len(norm(quote))
    return {"before": ("…" if i > 360 else "") + bundle[max(0, i - 360):i],
            "quote": bundle[i:i + q],
            "after": bundle[i + q:i + q + 300] + ("…" if len(bundle) > i + q + 300 else "")}


def model_json(row) -> dict:
    """The seven fields Stage 3 asked the model for, rebuilt from the stored row."""
    return {"is_data_related": bool(row["is_data_related"]),
            "weakness_type": row["weakness_type"], "affected_area": row["affected_area"],
            "evidence_quote": row["evidence_quote"], "is_remediated": bool(row["is_remediated"]),
            "fit_score": row["fit_score"], "reasoning": row["reasoning"]}


# ─── data assembly ───────────────────────────────────────────────────────────

def assemble(conn) -> dict:
    HK = "claude-haiku-4-5"
    q1 = lambda sql, *a: conn.execute(sql, a).fetchone()[0]

    # Funnel. "Sent to the LLM" = stored model answers + answers that were billed
    # but rejected (malformed JSON, failed schema, quote not in the filing). The
    # sets are computed on distinct documents so nothing is double counted.
    stored_sent = {(r[0], r[1]) for r in conn.execute(
        "SELECT accession, doc_name FROM extracted WHERE model=? AND pregate_pass=1", (HK,))}
    billed_bad = {(r[0], r[1]) for r in conn.execute(
        "SELECT accession, doc_name FROM errors WHERE stage='extract' AND model=? AND error_type IN "
        "('json_decode','pydantic_validation','quote_not_verbatim')", (HK,))}
    gated = {(r[0], r[1]) for r in conn.execute(
        "SELECT accession, doc_name FROM extracted WHERE model=? AND pregate_pass=0", (HK,))}
    no_section = {(r[0], r[1]) for r in conn.execute(
        "SELECT accession, doc_name FROM errors WHERE stage='extract' AND error_type='no_section'")}
    # Only documents that are in `filtered` right now count. A later re-collect can
    # change what survives the duplicate rule, leaving stale rows behind in errors.
    current = {(r[0], r[1]) for r in conn.execute("SELECT accession, doc_name FROM filtered")}
    stored_sent, billed_bad, gated, no_section = (x & current for x in
                                                  (stored_sent, billed_bad, gated, no_section))
    sent = stored_sent | billed_bad
    # Make the buckets mutually exclusive (a filing re-run after the gate was
    # widened can appear in more than one), so the displayed counts add up exactly.
    gated -= sent
    no_section -= sent | gated
    filtered_n = q1("SELECT COUNT(*) FROM filtered")
    accounted = len(sent | gated | no_section)

    status = {r["cik"]: dict(r) for r in conn.execute("SELECT * FROM v_lead_status")}
    lead_rows = leadlib.load_leads(conn)

    funnel = {
        "collected": q1("SELECT COUNT(*) FROM filings"),
        "after_filter": filtered_n,
        "sent_to_llm": len(sent),
        "data_related": q1("SELECT COUNT(*) FROM extracted WHERE model=? AND is_data_related=1", HK),
        "qualified": len(lead_rows),
        "enterprise": sum(1 for s in status.values() if s["status"].startswith("approved")
                          and s["effective_category"] == "enterprise"),
        "mid_market": sum(1 for s in status.values() if s["status"].startswith("approved")
                          and s["effective_category"] == "mid_market"),
        "pending": sum(1 for s in status.values() if s["status"] == "pending_review"),
        "skipped": sum(1 for s in status.values() if s["status"] == "skipped"),
        "gated_free": len(gated), "no_section": len(no_section),
        "unreconciled": filtered_n - accounted,
    }

    collect = [dict(r) for r in conn.execute(
        "SELECT query_month AS month, root_form AS form, COUNT(*) AS n FROM filings "
        "GROUP BY 1, 2 ORDER BY 1, 2")]

    drops = []
    for rule, label in (("sic_6770_shell", "SIC 6770 (blank-check shell)"),
                        ("no_ticker", "No stock ticker"),
                        ("duplicate_period", "Duplicate CIK + form + period")):
        names = [r[0] for r in conn.execute(
            "SELECT DISTINCT fi.company_name FROM filter_drops d JOIN filings fi "
            "ON fi.accession=d.accession AND fi.doc_name=d.doc_name WHERE d.rule=? "
            "ORDER BY fi.company_name LIMIT 2", (rule,))]
        drops.append({"rule": label, "count": q1("SELECT COUNT(*) FROM filter_drops WHERE rule=?", rule),
                      "examples": names})

    # Extract: one accepted and one rejected example. For the rejected one, prefer
    # a weakness the pipeline correctly declined: user access, then staffing.
    best = lead_rows[0]
    acc_row = conn.execute("SELECT * FROM extracted WHERE accession=? AND doc_name=? AND model=?",
                           (best["accession"], best["doc_name"], HK)).fetchone()
    rejected = None
    for wtype in ("system access", "staffing"):
        r = conn.execute(
            "SELECT e.*, f.company_name, f.root_form, f.form_type, f.filing_date FROM extracted e "
            "JOIN filtered f ON f.accession=e.accession AND f.doc_name=e.doc_name "
            "WHERE e.model=? AND e.pregate_pass=1 AND e.is_data_related=0 AND e.weakness_type=? "
            "AND e.evidence_quote != '' ORDER BY e.fit_score DESC, f.company_name LIMIT 1",
            (HK, wtype)).fetchone()
        if r:
            rejected = r
            break
    extract_ex = {
        "accepted": {"company": best["company_name"], "form": best["form_type"],
                     "date": best["filing_date"], "json": model_json(acc_row),
                     "text": excerpt_around(conn, best["accession"], best["doc_name"],
                                            best["evidence_quote"], best["root_form"])},
        "rejected": ({"company": rejected["company_name"], "form": rejected["form_type"],
                      "date": rejected["filing_date"], "json": model_json(rejected),
                      "text": excerpt_around(conn, rejected["accession"], rejected["doc_name"],
                                             rejected["evidence_quote"], rejected["root_form"])}
                     if rejected else None),
        "pregate_rejected": len(gated),
    }

    cls = conn.execute(
        "SELECT SUM(escalated=0) stayed, SUM(escalated=1) esc, COALESCE(SUM(haiku_cost),0) hc, "
        "COALESCE(SUM(sonnet_cost),0) sc, "
        "SUM(escalated=1 AND sonnet_category IS NOT NULL AND sonnet_category != haiku_category) flips "
        "FROM classified").fetchone()
    classify = {"stayed": cls["stayed"] or 0, "escalated": cls["esc"] or 0,
                "haiku_cost": cls["hc"], "sonnet_cost": cls["sc"], "flips": cls["flips"] or 0}

    leads_out = []
    for l in lead_rows:
        s = status.get(l["cik"], {})
        c = conn.execute("SELECT * FROM classified WHERE cik=?", (l["cik"],)).fetchone()
        contacts = []
        for ct in conn.execute("SELECT role, name, title, source FROM contacts WHERE cik=? "
                               "ORDER BY role", (l["cik"],)):
            contacts.append({"role": ct["role"], "title": ct["title"],
                             "name": short_name(ct["name"]), "source": ct["source"]})
        op = conn.execute("SELECT opener FROM openers WHERE cik=?", (l["cik"],)).fetchone()
        leads_out.append({
            "cik": l["cik"], "company": l["company_name"], "ticker": l["ticker"],
            "fit": l["fit_score"], "weakness": l["weakness_type"], "area": l["affected_area"],
            "remediated": bool(l["is_remediated"]), "quote": l["evidence_quote"],
            "form": l["form_type"], "date": l["filing_date"], "url": l["filing_url"],
            "industry": l["industry"], "revenue": l["revenue"], "headcount": l["headcount"],
            "regulated": l["regulatory_exposure"], "priority": l["priority_flag"],
            "cdo": l["cdo_title"],
            "category": s.get("effective_category") if s else None,
            "confidence": c["confidence"] if c else None,
            "final_model": c["final_model"] if c else None,
            "haiku_conf": c["haiku_confidence"] if c else None,
            "haiku_cat": c["haiku_category"] if c else None,
            "escalated": bool(c["escalated"]) if c else False,
            "reasoning": c["reasoning"] if c else None,
            "status": s.get("status") if s else None,
            "review_reason": s.get("reason") if s else None,
            "decision": s.get("decision") if s else None,
            "contacts": contacts, "opener": op["opener"] if op else None,
        })

    spend = conn.execute("SELECT COALESCE(SUM(cost_usd),0) FROM runs").fetchone()[0]
    # Models that actually produced results in this run (stand-ins excluded).
    used = {r[0] for r in conn.execute("SELECT DISTINCT model FROM extracted WHERE model NOT LIKE 'dryrun%'")}
    used |= {r[0] for r in conn.execute("SELECT DISTINCT final_model FROM classified")}
    used |= {r[0] for r in conn.execute("SELECT DISTINCT model FROM openers")}
    if conn.execute("SELECT 1 FROM classified WHERE sonnet_category IS NOT NULL").fetchone():
        used.add("claude-sonnet-5")
    if conn.execute("SELECT 1 FROM classified WHERE haiku_category IS NOT NULL").fetchone():
        used.add("claude-haiku-4-5")
    models = sorted(m for m in used if m and not m.startswith("dryrun"))
    run_date = conn.execute("SELECT substr(MAX(finished_at),1,10) FROM runs WHERE stage != 'showcase'"
                            ).fetchone()[0]
    window = conn.execute("SELECT MIN(filing_date), MAX(filing_date) FROM filings").fetchone()

    return {"funnel": funnel, "collect": collect, "drops": drops, "extract": extract_ex,
            "classify": classify, "leads": leads_out,
            "review": {"threshold": common.REVIEW_THRESHOLD,
                       "flagged": [x for x in leads_out if status.get(x["cik"], {}).get("needs_review")],
                       "auto": sum(1 for x in leads_out if x["status"] == "approved_auto")},
            "meta": {"spend": round(spend, 4), "models": models, "run_date": run_date,
                     "filings_from": window[0], "filings_to": window[1], "stack": STACK}}


# ─── page ────────────────────────────────────────────────────────────────────
#
# DESIGN RULE: the page must be complete WITHOUT JavaScript. Every number, table
# and lead is rendered here, in Python, as plain HTML and CSS. An earlier version
# drew all of it with JavaScript after load, so any viewer that does not run
# scripts (static preview panes, Quick Look, some email and file previewers)
# showed an empty shell. JavaScript now only adds extras: the dark-mode toggle,
# the slide-in detail dialog, and a check that the embedded data matches the page.

from html import escape as esc
from math import sqrt


def money(n):
    if n is None:
        return "—"
    return f"${n/1e9:.2f}B" if n >= 1e9 else f"${n/1e6:.1f}M" if n >= 1e6 else f"${n:,.0f}"


def fmt(n):
    return "—" if n is None else f"{n:,}"


def cap(s):
    return "—" if not s else s.replace("_", "-").capitalize()


def model_name(m):
    return "—" if not m else "Haiku" if "haiku" in m else "Sonnet" if "sonnet" in m else m


def pill(cat):
    if not cat:
        return '<span class="pill off">unclassified</span>'
    return f'<span class="pill {"ent" if cat == "enterprise" else "mid"}">{esc(cap(cat))}</span>'


def render_funnel(f):
    steps = [("Filings collected", f["collected"]), ("After filter", f["after_filter"]),
             ("Sent to the LLM", f["sent_to_llm"]), ("Data-related", f["data_related"]),
             ("Qualified leads", f["qualified"]), ("Enterprise", f["enterprise"]),
             ("Mid-market", f["mid_market"])]
    top = sqrt(max(n for _, n in steps) or 1)
    bars = "".join(
        f'<div class="bar"><span>{esc(l)}</span><span><i style="width:{max(1.5, sqrt(n) / top * 100):.1f}%"></i></span>'
        f'<b>{fmt(n)}</b></div>' for l, n in steps)
    note = (f"Bar length is on a square-root scale so small counts stay visible. {fmt(f['gated_free'])} filings were "
            f"turned away for free by a local keyword check before any model call, and {f['no_section']} had no "
            f"readable controls section.")
    if f["pending"] or f["skipped"]:
        note += f" Not yet routed: {f['pending']} awaiting review, {f['skipped']} skipped."
    if f["unreconciled"]:
        note += f" Footnote: {f['unreconciled']} filings are not accounted for by these buckets."
    return f'<div class="card"><div id="funnel">{bars}</div><p class="note" id="funnel-note">{esc(note)}</p></div>'


def render_collect(rows):
    months = sorted({r["month"] for r in rows})
    forms = sorted({r["form"] for r in rows})
    get = lambda m, fm: next((r["n"] for r in rows if r["month"] == m and r["form"] == fm), 0)
    top = max(sum(get(m, fm) for fm in forms) for m in months) or 1
    cols = ""
    for m in months:
        segs = "".join(
            f'<div class="seg f{j % 3}" style="height:{get(m, fm) / top * 150:.0f}px" '
            f'title="{esc(fm)}: {get(m, fm)}">{get(m, fm)}</div>' for j, fm in enumerate(forms))
        cols += f'<div class="mcol"><div class="mstack">{segs}</div><div class="mlab">{esc(m)}</div></div>'
    legend = "".join(f'<span class="lg"><b class="f{j % 3}t">■</b> {esc(fm)}</span>' for j, fm in enumerate(forms))
    return f'<div class="card"><div class="mbars">{cols}</div><p class="note">{legend}</p></div>'


def table(headers, rows):
    head = "".join(f"<th>{esc(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f'<div class="scroll"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def render_filter(drops):
    return '<div class="card">' + table(["Rule", "Dropped", "Examples"], [
        [esc(d["rule"]), fmt(d["count"]), esc(" · ".join(d["examples"]) or "—")] for d in drops]) + "</div>"


def side(ex, ok, label):
    if not ex:
        return f'<div class="card cmp"><h3>{esc(label)}</h3><p class="note">No example of this kind in the data.</p></div>'
    t = ex["text"]
    quote = f'<mark class="mark">{esc(t["quote"])}</mark>' if t["quote"] else ""
    return (f'<div class="card cmp"><h3 class="{"ok" if ok else "no"}">{"✓ " if ok else "✗ "}{esc(label)}</h3>'
            f'<p class="note">{esc(ex["company"])} · {esc(ex["form"])} filed {esc(ex["date"])}</p>'
            f'<p style="font-size:.85rem">{esc(t["before"])}{quote}{esc(t["after"])}</p>'
            f'<pre>{esc(json.dumps(ex["json"], indent=2))}</pre></div>')


def render_extract(ex):
    return ('<div class="grid g2">' + side(ex["accepted"], True, "Accepted: data-related weakness")
            + side(ex["rejected"], False, "Rejected: not a data problem") + "</div>"
            '<p class="note">Left and right are the same pipeline and the same prompt. The model separates weaknesses '
            'about the accuracy or completeness of data (a fit) from weaknesses about access or staffing (not a fit).</p>')


def render_enrich(leads):
    rows = [[esc(l["company"]), esc(l["industry"] or "—"), money(l["revenue"]), fmt(l["headcount"]),
             f'<span class="pill {"" if l["regulated"] == "High" else "off"}">{esc(l["regulated"] or "—")}</span>'
             + (" ★" if l["priority"] == "high" else "")] for l in leads]
    return ('<div class="card">' + table(["Company", "Industry", "Revenue", "Headcount", "Regulated"], rows)
            + '<p class="note">★ = high-priority regulated industry. Headcount comes from Clay; revenue from SEC XBRL '
              'filings. A dash means the source had no value.</p></div>')


def render_classify(c, leads):
    stat = ('<div class="stat card">'
            f'<div><b>{c["stayed"]}</b>stayed on Haiku</div><div><b>{c["escalated"]}</b>escalated to Sonnet</div>'
            f'<div><b>{c["flips"]}</b>answers Sonnet changed</div><div><b>${c["haiku_cost"]:.4f}</b>Haiku tier</div>'
            f'<div><b>${c["sonnet_cost"]:.4f}</b>Sonnet tier</div></div>')
    rows = [[esc(l["company"]), pill(l["category"]),
             "—" if l["confidence"] is None else f'{l["confidence"]:.2f}', esc(model_name(l["final_model"])),
             esc(f'{cap(l["haiku_cat"])} {l["haiku_conf"]:.2f} (re-checked)') if l["escalated"] else "kept"]
            for l in leads]
    return stat + '<div style="margin-top:14px" class="card">' + table(
        ["Company", "Category", "Confidence", "Final call", "Haiku said"], rows) + "</div>"


def render_review(r):
    if not r["flagged"]:
        return (f'<div class="card"><p class="lede">No lead fell below {r["threshold"]} confidence, so none needed '
                f'human review: all {r["auto"]} passed automatically.</p></div>')

    def resolution(l):
        if l["status"] == "pending_review":
            return '<span class="pill warn">awaiting decision</span>'
        if l["status"] == "skipped":
            return '<span class="pill off">skipped</span>'
        return f'<span class="pill">approved as {esc(cap(l["decision"]))}</span>'
    rows = [[esc(l["company"]), esc(l["review_reason"] or "—"), resolution(l)] for l in r["flagged"]]
    return (f'<div class="card"><p class="lede">{r["auto"]} leads passed automatically at {r["threshold"]} confidence '
            f'or higher. {len(r["flagged"])} needed a person.</p>'
            + table(["Company", "Why it was flagged", "Resolution"], rows) + "</div>")


def render_lead(l):
    approved = bool(l["status"] and l["status"].startswith("approved"))
    contacts = "".join(
        f'<div>{esc(c["title"] or "—")}{(", " + esc(c["name"])) if c["name"] else ""}'
        f'<span class="note"> via {esc(c["source"])}</span></div>' for c in l["contacts"]) or "none found"
    if l["opener"]:
        opener = f'<blockquote>{esc(l["opener"])}</blockquote>'
    else:
        why = ("not approved yet" if l["status"] == "pending_review" else "lead was skipped"
               if l["status"] == "skipped" else "not drafted")
        opener = f'<p class="note">No opener: {why}.</p>'
    conf = "" if l["confidence"] is None else f'confidence {l["confidence"]:.2f} · decided by {esc(model_name(l["final_model"]))}'
    held = "" if approved else (f'<p class="note"><b>Held back from routing:</b> {esc(l["review_reason"] or l["status"] or "")}</p>')
    url = l["url"] if str(l["url"]).startswith("https://www.sec.gov/") else "#"
    detail = (f'<div class="detail"><h3>{esc(l["company"])}</h3><div class="note">{esc(l["ticker"] or "")} · fit score {l["fit"]}</div>'
              f'<p>{pill(l["category"])} <span class="note">{conf}</span></p>{held}'
              f'<p class="note">{esc(l["reasoning"] or "")}</p>'
              f'<blockquote>“{esc(l["quote"])}”</blockquote>'
              f'<p><a href="{esc(url)}" target="_blank" rel="noopener noreferrer">View the {esc(l["form"])} on SEC.gov ↗</a>'
              f'<span class="note"> filed {esc(l["date"])}</span></p>'
              f'<dl><dt>Weakness</dt><dd>{esc(l["weakness"])} · {esc(l["area"])}{" · already remediated" if l["remediated"] else ""}</dd>'
              f'<dt>Industry</dt><dd>{esc(l["industry"] or "—")}</dd><dt>Revenue</dt><dd>{money(l["revenue"])}</dd>'
              f'<dt>Headcount</dt><dd>{fmt(l["headcount"])}</dd><dt>Regulated</dt><dd>{esc(l["regulated"] or "—")}</dd>'
              f'<dt>Data leadership</dt><dd>{esc(l["cdo"] + " (found)") if l["cdo"] else "none seen (unknown, not proof of absence)"}</dd>'
              f'<dt>Contacts</dt><dd>{contacts}</dd></dl><h4 style="margin:14px 0 4px">Drafted opener</h4>{opener}</div>')
    motion = pill(l["category"]) if approved else (
        '<span class="pill warn">awaiting review</span>' if l["status"] == "pending_review"
        else '<span class="pill off">skipped</span>')
    titles = " · ".join(esc(c["title"] or "") for c in l["contacts"]) or "—"
    return (f'<details class="lead{"" if approved else " held"}" data-cik="{esc(l["cik"])}"><summary>'
            f'<span class="c1"><b>{esc(l["company"])}</b></span><span class="c2">{motion}</span>'
            f'<span class="c3">{l["fit"]}</span><span class="c4">{titles}</span>'
            f'<span class="c5">{esc(l["opener"]) if l["opener"] else "—"}</span></summary>{detail}</details>')


def render_route(leads):
    ok = sorted((l for l in leads if l["status"] and l["status"].startswith("approved")),
                key=lambda l: (l["category"] != "enterprise", -l["fit"]))
    held = sorted((l for l in leads if not (l["status"] and l["status"].startswith("approved"))), key=lambda l: -l["fit"])
    head = ('<div class="lhead"><span class="c1">Company</span><span class="c2">Motion</span><span class="c3">Fit</span>'
            '<span class="c4">Contacts found</span><span class="c5">Opener</span></div>')
    out = '<div class="card leads">' + head + "".join(render_lead(l) for l in ok)
    if held:
        out += '<div class="lsep">Held back from routing</div>' + "".join(render_lead(l) for l in held)
    return out + ('</div><p class="note">Every lead is listed. Click a lead for the evidence, the SEC link and the full '
                  'detail. Approved leads come first (enterprise, then by fit score).</p>')


CSS = r"""
:root{--bg:#f6f7f9;--panel:#fff;--ink:#16202b;--mute:#5a6776;--line:#dfe4ea;--acc:#1f5fbf;--acc2:#0f8a6a;
--warn:#b7791f;--bad:#b4403a;--chip:#eaf1fb;--mark:#fff3b0;--shadow:0 1px 2px rgba(0,0,0,.06),0 4px 14px rgba(0,0,0,.05)}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#0f141a;--panel:#171e26;--ink:#e6ebf1;
--mute:#98a4b3;--line:#2a3441;--acc:#6aa5ff;--acc2:#4cc9a3;--warn:#e0b05a;--bad:#f08a84;--chip:#1c2a3d;--mark:#4a4320;--shadow:none}}
:root[data-theme=dark]{--bg:#0f141a;--panel:#171e26;--ink:#e6ebf1;--mute:#98a4b3;--line:#2a3441;--acc:#6aa5ff;
--acc2:#4cc9a3;--warn:#e0b05a;--bad:#f08a84;--chip:#1c2a3d;--mark:#4a4320;--shadow:none}
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
.wrap{max-width:1040px;margin:0 auto;padding:0 18px}
header{padding:34px 0 20px}header h1{font-size:clamp(1.6rem,4vw,2.3rem);margin:0 0 8px;letter-spacing:-.02em}
header p{margin:0;color:var(--mute);max-width:70ch}
.top{display:flex;justify-content:space-between;gap:12px;align-items:center;margin-bottom:14px;flex-wrap:wrap}
.tag{font-size:.78rem;color:var(--mute);border:1px solid var(--line);border-radius:99px;padding:3px 10px}
button.btn{background:var(--panel);color:var(--ink);border:1px solid var(--line);border-radius:8px;padding:6px 12px;cursor:pointer;font:inherit;font-size:.85rem}
nav{position:sticky;top:0;background:var(--bg);border-bottom:1px solid var(--line);z-index:5}
nav .wrap{display:flex;gap:4px;overflow-x:auto;padding-top:8px;padding-bottom:8px}
nav a{color:var(--mute);text-decoration:none;padding:4px 10px;border-radius:99px;white-space:nowrap;font-size:.85rem}
nav a:hover{background:var(--chip);color:var(--ink)}
section{padding:30px 0 6px}
h2{font-size:1.25rem;margin:0 0 4px}h2 span{color:var(--acc);font-weight:600;margin-right:8px;font-size:.9rem}
.lede{color:var(--mute);margin:0 0 16px;max-width:74ch}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px;box-shadow:var(--shadow)}
.grid{display:grid;gap:14px}.g2{grid-template-columns:repeat(auto-fit,minmax(300px,1fr))}
.bar{display:grid;grid-template-columns:150px 1fr 64px;gap:10px;align-items:center;margin:8px 0;font-size:.92rem}
.bar i{display:block;height:22px;border-radius:5px;background:var(--acc);min-width:4px}
.bar b{text-align:right;font-variant-numeric:tabular-nums}
.note{font-size:.82rem;color:var(--mute);margin-top:10px}
table{width:100%;border-collapse:collapse;font-size:.88rem}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--mute);font-weight:600;font-size:.76rem;text-transform:uppercase;letter-spacing:.04em}
.scroll{overflow-x:auto}
.pill{display:inline-block;padding:1px 9px;border-radius:99px;font-size:.78rem;background:var(--chip);color:var(--acc);white-space:nowrap}
.pill.ent{background:var(--acc);color:#fff}.pill.mid{background:var(--acc2);color:#fff}
.pill.warn{background:transparent;border:1px solid var(--warn);color:var(--warn)}
.pill.off{background:transparent;border:1px solid var(--line);color:var(--mute)}
.mark{background:var(--mark);padding:0 2px;border-radius:3px;color:inherit}
pre{margin:0;white-space:pre-wrap;word-break:break-word;font:.8rem/1.5 ui-monospace,SFMono-Regular,Menlo,monospace;
background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:10px}
.cmp h3{margin:0 0 6px;font-size:.95rem}.ok{color:var(--acc2)}.no{color:var(--bad)}
.stat{display:flex;gap:22px;flex-wrap:wrap}.stat div b{display:block;font-size:1.4rem}.stat div{font-size:.82rem;color:var(--mute)}
dialog{border:0;padding:0;background:transparent;max-width:100vw;max-height:100vh}
dialog::backdrop{background:rgba(0,0,0,.45)}
.sheet{background:var(--panel);color:var(--ink);width:min(560px,100vw);height:100vh;overflow:auto;padding:20px;margin-left:auto;
border-left:1px solid var(--line)}
@media (max-width:640px){dialog{margin:auto 0 0 0;width:100vw}.sheet{width:100vw;height:auto;max-height:88vh;border-radius:16px 16px 0 0;
border-left:0;border-top:1px solid var(--line)}.bar{grid-template-columns:110px 1fr 52px}}
.detail h3{margin:0 0 2px}.detail dl{display:grid;grid-template-columns:120px 1fr;gap:6px 12px;margin:14px 0;font-size:.9rem}
.detail dt{color:var(--mute)}.detail dd{margin:0}.detail blockquote{margin:10px 0;padding:8px 12px;border-left:3px solid var(--acc);background:var(--bg)}
a{color:var(--acc)}footer{margin:40px 0 30px;padding-top:18px;border-top:1px solid var(--line);color:var(--mute);font-size:.86rem}
footer .row{display:flex;gap:6px 22px;flex-wrap:wrap;margin-bottom:8px}.disc{font-size:.8rem;margin-top:10px}
"""


CSS_EXTRA = r"""
.mbars{display:flex;gap:18px;align-items:flex-end;justify-content:space-around;min-height:190px;padding-top:6px}
.mcol{display:flex;flex-direction:column;align-items:center;flex:1;max-width:120px}
.mstack{display:flex;flex-direction:column-reverse;width:100%;justify-content:flex-start}
.seg{color:#fff;font-size:.78rem;text-align:center;display:flex;align-items:center;justify-content:center;min-height:2px;overflow:hidden}
.seg:first-child{border-radius:0 0 4px 4px}.seg:last-child{border-radius:4px 4px 0 0}
.f0{background:var(--acc)}.f1{background:var(--acc2)}.f2{background:var(--warn)}
.f0t{color:var(--acc)}.f1t{color:var(--acc2)}.f2t{color:var(--warn)}
.mlab{font-size:.78rem;color:var(--mute);margin-top:6px}.lg{margin-right:14px}
.banner{background:var(--mark);border-bottom:2px solid var(--warn);padding:8px 18px;text-align:center;font-size:.88rem}
.leads{padding:0;overflow:hidden}
.lhead,.lead>summary{display:grid;grid-template-columns:minmax(130px,1.1fr) 112px 40px minmax(130px,1fr) minmax(190px,2fr);gap:12px;
align-items:start;padding:11px 14px}
.lhead{color:var(--mute);font-size:.74rem;text-transform:uppercase;letter-spacing:.04em;font-weight:600;border-bottom:1px solid var(--line)}
.lead{border-bottom:1px solid var(--line)}.lead:last-child{border-bottom:0}
.lead>summary{cursor:pointer;list-style:none;font-size:.88rem}.lead>summary::-webkit-details-marker{display:none}
.lead>summary:hover{background:var(--chip)}.lead.held>summary{opacity:.72}
.lead .detail{padding:4px 18px 18px}.lsep{padding:10px 14px;background:var(--bg);color:var(--mute);font-size:.78rem;
text-transform:uppercase;letter-spacing:.04em;border-bottom:1px solid var(--line)}
.c5{color:var(--mute)}
@media (max-width:760px){.lhead{display:none}.lead>summary{grid-template-columns:1fr auto;gap:4px 10px}
.c4,.c5{grid-column:1/-1}.c3{display:none}}
#data-warning{background:var(--mark);border:1px solid var(--warn);border-radius:8px;padding:8px 12px;margin:12px 0;font-size:.88rem}
"""

JS = r"""
(function(){
 var root=document.documentElement;
 try{var t=localStorage.getItem('theme');if(t)root.dataset.theme=t}catch(e){}
 var tb=document.getElementById('theme');
 if(tb)tb.addEventListener('click',function(){var dark=root.dataset.theme?root.dataset.theme==='dark':matchMedia('(prefers-color-scheme:dark)').matches;
  root.dataset.theme=dark?'light':'dark';try{localStorage.setItem('theme',root.dataset.theme)}catch(e){}});
 // Self-check: the embedded JSON must parse and match what was rendered. A mismatch is shown, never hidden.
 try{var D=JSON.parse(document.getElementById('data').textContent);
  var n=document.querySelectorAll('details.lead').length;
  if(!D.leads||D.leads.length!==n)throw new Error('page shows '+n+' leads but the embedded data has '+(D.leads?D.leads.length:0));
 }catch(err){var w=document.createElement('div');w.id='data-warning';w.textContent='Data check failed: '+err.message;
  var m=document.querySelector('.wrap');if(m)m.insertBefore(w,m.firstChild)}
 // Detail dialog: enhances the native <details>; without JS the details simply expand in place.
 var dlg=document.getElementById('panel'),sheet=document.getElementById('sheet');
 if(dlg&&dlg.showModal){
  document.querySelectorAll('details.lead>summary').forEach(function(s){s.addEventListener('click',function(e){
   e.preventDefault();var d=s.parentElement.querySelector('.detail').cloneNode(true);
   var b=document.createElement('button');b.className='btn';b.type='button';b.style.float='right';b.textContent='Close';
   b.addEventListener('click',function(){dlg.close()});sheet.replaceChildren(b,d);dlg.showModal()})});
  dlg.addEventListener('click',function(e){if(e.target===dlg)dlg.close()});
 }
})();
"""

HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>SEC Material-Weakness Lead Pipeline</title>
<meta name="claude:search" content="A single-page walkthrough of a lead-generation pipeline: SEC filings that disclose data-related control weaknesses are collected, filtered, scored by language models, enriched, classified as enterprise or mid-market, and routed with a drafted opener. It shows a funnel, a stage-by-stage walkthrough with real examples, and a clickable list of fifteen leads. Light and dark themes; works on a phone.">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns=%27http://www.w3.org/2000/svg%27 viewBox=%270 0 100 100%27%3E%3Ctext y=%27.9em%27 font-size=%2790%27%3E%F0%9F%93%8A%3C/text%3E%3C/svg%3E">
<style>__CSS__</style></head><body>
__BANNER__<div class="wrap"><header><div class="top"><span class="tag">Portfolio prototype · real run data</span>
<button class="btn" id="theme" type="button">Light / dark</button></div>
<h1>From SEC filings to a ranked, routed lead list</h1>
<p>This pipeline searches SEC filings for companies that disclosed a control weakness tied to bad, missing or unreconciled data, then scores each one, classifies the sales motion, and drafts a first line for outreach. Every step below shows real output from one run over filings dated <span id="window">__WINDOW__</span>.</p></header></div>
<nav><div class="wrap"><a href="#funnel-s">Funnel</a><a href="#collect-s">Collect</a><a href="#filter-s">Filter</a><a href="#extract-s">Extract</a><a href="#enrich-s">Enrich</a><a href="#classify-s">Classify</a><a href="#review-s">Review</a><a href="#route-s">Route</a></div></nav>
<div class="wrap">
<section id="funnel-s"><h2><span>Overview</span>The funnel</h2><p class="lede">How many filings survive each step, from everything collected to the final enterprise and mid-market lists.</p>__FUNNEL__</section>
<section id="collect-s"><h2><span>1</span>Collect</h2><p class="lede">Query SEC EDGAR full-text search for the exact phrase “material weakness” in 10-K and 8-K filings, one month at a time so no results are lost to the search cap.</p>__COLLECT__</section>
<section id="filter-s"><h2><span>2</span>Filter</h2><p class="lede">Drop what can never become a lead, with no model calls. Shells are caught by SIC code, never by name, because a name containing “Trust” is often a bank.</p>__FILTER__</section>
<section id="extract-s"><h2><span>3</span>Extract</h2><p class="lede">A model reads the controls section and returns structured JSON. Anything malformed or with an invented quote is rejected, not trusted.</p><div id="extract">__EXTRACT__</div></section>
<section id="enrich-s"><h2><span>4</span>Enrich</h2><p class="lede">Add size and industry from SEC data and Clay, and flag regulated industries.</p><div id="enrich">__ENRICH__</div></section>
<section id="classify-s"><h2><span>5</span>Classify</h2><p class="lede">Haiku decides enterprise or mid-market first. When it is under 90% sure, Sonnet re-checks and its answer stands, so the larger model is paid for only where it matters.</p><div id="classify">__CLASSIFY__</div></section>
<section id="review-s"><h2><span>6</span>Review</h2><p class="lede">Anything still under __REVIEWPCT__ confidence after the Sonnet re-check waits for a person. A manual decision always overrides the classifier.</p><div id="review">__REVIEW__</div></section>
<section id="route-s"><h2><span>7</span>Route</h2><p class="lede">Approved leads get contacts (CFO or Controller, and a data leader) and a drafted opener that cites their own filing.</p><div id="route">__ROUTE__</div></section>
<footer><div class="row"><span>LLM spend <b id="spend">__SPEND__</b></span><span>Models <b id="models">__MODELS__</b></span><span>Run date <b id="rundate">__RUNDATE__</b></span></div>
<div>Stack: <span id="stack">__STACK__</span></div>
<p class="disc">Scores and categories are AI-generated from public SEC filings over a three-month sample of fifteen companies; treat them as a ranked shortlist, not verdicts. Spend covers language-model calls only; Clay and Apollo credits are tracked in those tools. Contacts are shown by job title and first name with last initial; no emails, phone numbers or profile links are included.</p></footer></div>
<dialog id="panel"><div class="sheet" id="sheet"></div></dialog>
<script id="data" type="application/json">__DATA__</script><script>__JS__</script></body></html>
"""


def render_page(data: dict, dry: bool) -> str:
    """Assemble the full page. All visible content is produced here, not by JavaScript."""
    m = data["meta"]
    banner = ('<div class="banner"><b>LAYOUT TEST.</b> Classifications, contacts and openers on this page are '
              'dry-run stand-ins, not real model output.</div>' if dry else "")
    blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")      # "</" can never close the script block
    fills = {
        "__BANNER__": banner, "__REVIEWPCT__": f'{round(data["review"]["threshold"] * 100)}%', "__WINDOW__": esc(f'{m["filings_from"]} to {m["filings_to"]}'),
        "__FUNNEL__": render_funnel(data["funnel"]), "__COLLECT__": render_collect(data["collect"]),
        "__FILTER__": render_filter(data["drops"]), "__EXTRACT__": render_extract(data["extract"]),
        "__ENRICH__": render_enrich(data["leads"]), "__CLASSIFY__": render_classify(data["classify"], data["leads"]),
        "__REVIEW__": render_review(data["review"]), "__ROUTE__": render_route(data["leads"]),
        "__SPEND__": f'${m["spend"]:.2f}', "__MODELS__": esc(", ".join(model_name(x) for x in m["models"]) or "—"),
        "__RUNDATE__": esc(m["run_date"] or "—"), "__STACK__": esc(" · ".join(m["stack"])),
    }
    html = HTML.replace("__CSS__", CSS + CSS_EXTRA).replace("__JS__", JS)
    for key, value in fills.items():
        html = html.replace(key, value)
    return html.replace("__DATA__", blob)       # last, so data text can never be mistaken for a placeholder


PRIVACY_PATTERNS = {
    "email address": re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),
    "phone number": re.compile(r"(?<!\d)\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)"),
    "LinkedIn link": re.compile(r"linkedin\.com", re.I),
}


def privacy_scan(html: str) -> list[str]:
    """Names of any forbidden patterns found. An empty list means the page is clean."""
    return [name for name, rx in PRIVACY_PATTERNS.items() if rx.search(html)]


def main() -> int:
    parser = common.base_parser(__doc__)
    parser.add_argument("--out", default="prototype/index.html")
    parser.add_argument("--allow-dryrun", action="store_true",
                        help="build even if some rows came from --dry-run stand-ins")
    args = parser.parse_args()
    common.setup_logging(args.verbose)
    conn = common.db(args.db)

    with common.RunLogger(conn, "showcase", args) as run:
        dry = conn.execute("SELECT (SELECT COUNT(*) FROM classified WHERE final_model LIKE 'dryrun%') + "
                           "(SELECT COUNT(*) FROM openers WHERE model LIKE 'dryrun%')").fetchone()[0]
        if dry and not args.allow_dryrun:
            log.error("%d rows come from --dry-run stand-ins, not real models. Run classify.py and "
                      "route.py for real first (or pass --allow-dryrun for a layout test).", dry)
            return 2
        if not conn.execute("SELECT 1 FROM classified LIMIT 1").fetchone():
            log.error("no classified leads yet: run classify.py first")
            return 2

        data = assemble(conn)
        html = render_page(data, dry=bool(dry))

        found = privacy_scan(html)
        if found:
            log.error("PRIVACY CHECK FAILED: the page would contain a %s. Not written.", ", ".join(found))
            return 3

        out = Path(args.out)
        if not out.is_absolute():
            out = common.PROJECT_ROOT / out
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(html, encoding="utf-8")
        run.records_out = len(data["leads"])
        log.info("wrote %s (%.0f KB, %d leads) - privacy scan clean", out, len(html) / 1024, len(data["leads"]))
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
