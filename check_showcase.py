#!/usr/bin/env python3
"""
check_showcase.py — opens the showcase page in a real headless browser and checks it.

    python check_showcase.py                          # checks prototype/index.html
    python check_showcase.py prototype/index.dryrun.html

It loads the page TWICE: once normally, and once with JavaScript switched off. The
second run matters: a viewer that does not run scripts (a static preview pane, Quick
Look, some email and file previewers) must still show every number and every lead.
An earlier version of the page drew everything with JavaScript and showed an empty
shell in exactly those viewers; only a no-JavaScript run catches that.

What it checks, with the expected values read from the page's own embedded JSON:
  - no console errors, no uncaught page errors, no failed requests (JavaScript on)
  - the embedded JSON is present, parses, and is non-empty (record counts printed)
  - the intro date range, the funnel numbers, and one row per lead in every section
  - clicking a lead opens its detail panel (JS on) or expands it natively (JS off)
  - screenshots saved to prototype/_check/

This is a developer tool, not part of the pipeline. It needs Playwright, which is
deliberately NOT in requirements.txt:
    pip install playwright
It uses your installed Google Chrome when present, else Playwright's own Chromium
(`playwright install chromium`).
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def embedded_data(html: str) -> dict:
    m = re.search(r'<script id="data" type="application/json">(.*?)</script>', html, re.S)
    if not m:
        raise SystemExit("FAIL: no <script id=\"data\" type=\"application/json\"> block in the page")
    return json.loads(m.group(1).replace("<\\/", "</"))


def main() -> int:
    from playwright.sync_api import sync_playwright

    path = Path(sys.argv[1] if len(sys.argv) > 1 else "prototype/index.html")
    path = path if path.is_absolute() else ROOT / path
    if not path.exists():
        print(f"FAIL: {path} does not exist. Build it first: python build_showcase.py")
        return 2

    html = path.read_text(encoding="utf-8")
    D = embedded_data(html)
    n_leads = len(D["leads"])
    shots = path.parent / "_check"
    shots.mkdir(exist_ok=True)
    failures: list[str] = []

    def check(ok: bool, msg: str) -> None:
        print(("  ok    " if ok else "  FAIL  ") + msg)
        if not ok:
            failures.append(msg)

    print(f"page: {path}  ({len(html) // 1024} KB)")
    print(f"embedded JSON: {len(json.dumps(D))} chars | records: leads={n_leads}, "
          f"collect rows={len(D['collect'])}, filter rules={len(D['drops'])}, "
          f"review flagged={len(D['review']['flagged'])}, funnel fields={len(D['funnel'])}")
    check(n_leads > 0 and len(D["collect"]) > 0, "embedded JSON is present and non-empty")
    check("</" not in re.search(r'<script id="data" type="application/json">(.*?)</script>', html, re.S).group(1),
          'embedded JSON contains no raw "</" (cannot terminate the script block early)')

    F = D["funnel"]
    expect_funnel = [f"{F[k]:,}" for k in ("collected", "after_filter", "sent_to_llm", "data_related",
                                          "qualified", "enterprise", "mid_market")]

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", headless=True)
        except Exception:
            browser = p.chromium.launch(headless=True)

        for js in (True, False):
            label = "JavaScript ON" if js else "JavaScript OFF"
            print(f"\n== {label} ==")
            ctx = browser.new_context(java_script_enabled=js, viewport={"width": 1100, "height": 900})
            page = ctx.new_page()
            console, errors, failed = [], [], []
            page.on("console", lambda m: console.append(f"{m.type}: {m.text}") if m.type in ("error", "warning") else None)
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("requestfailed", lambda r: failed.append(r.url))
            page.goto(path.as_uri())
            page.wait_for_timeout(500)

            count = lambda sel: page.locator(sel).count()
            if js:
                check(not console, f"no console errors or warnings {console or ''}")
                check(not errors, f"no uncaught page errors {errors or ''}")
                check(not failed, f"no failed network requests {failed or ''}")
                check(count("#data-warning") == 0, "page's own data self-check passed")
            check(page.locator("#window").inner_text() == f"{D['meta']['filings_from']} to {D['meta']['filings_to']}",
                  "intro shows the filing date range")
            shown = page.locator("#funnel .bar b").all_inner_texts()
            check(shown == expect_funnel, f"funnel shows the real counts {shown}")
            check(count("#enrich tbody tr") == n_leads, f"enrich table lists all {n_leads} leads")
            check(count("#classify tbody tr") == n_leads, f"classify table lists all {n_leads} leads")
            check(count("#review tbody tr") == len(D["review"]["flagged"]), "review table matches flagged leads")
            check(count("#route details.lead") == n_leads, f"final list shows all {n_leads} leads")
            check(page.locator("#spend").inner_text().startswith("$"), f"footer spend shown ({page.locator('#spend').inner_text()})")

            first = page.locator("#route details.lead > summary").first
            company = D["leads"][0]["company"]
            first.click()
            page.wait_for_timeout(300)
            if js:
                opened = page.evaluate("document.getElementById('panel').open")
                heading = page.locator("#sheet h3").inner_text() if opened else ""
                check(opened and bool(heading), f"clicking a lead opens its detail panel ({heading!r})")
                page.screenshot(path=str(shots / "panel_js_on.png"))
                page.keyboard.press("Escape")
                page.screenshot(path=str(shots / "full_js_on.png"), full_page=True)
            else:
                ok = page.locator("#route details.lead[open] .detail h3").first.is_visible()
                check(ok, "clicking a lead expands its detail natively, no JavaScript")
                page.screenshot(path=str(shots / "full_js_off.png"), full_page=True)
            ctx.close()

        # Phone width, JavaScript on.
        ctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2)
        page = ctx.new_page()
        page.goto(path.as_uri())
        page.wait_for_timeout(400)
        overflow = page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth + 1")
        print("\n== phone width (390px) ==")
        check(not overflow, "no horizontal scrolling on a phone")
        # Viewport-sized shots, NOT full_page: Chrome tiles and repeats any capture taller
        # than 16,384 px, which makes a long page look duplicated.
        page.screenshot(path=str(shots / "phone_top.png"))
        page.locator("#funnel-s").scroll_into_view_if_needed()
        page.screenshot(path=str(shots / "phone_funnel.png"))
        page.locator("#route-s").scroll_into_view_if_needed()
        page.screenshot(path=str(shots / "phone_route.png"))
        page.locator("#route details.lead > summary").first.click()
        page.wait_for_timeout(300)
        page.screenshot(path=str(shots / "phone_panel.png"))
        ctx.close()
        browser.close()

    print(f"\nscreenshots: {shots}")
    print("ALL CHECKS PASSED" if not failures else f"{len(failures)} CHECK(S) FAILED")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
