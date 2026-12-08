"""
common.py — shared plumbing for the five pipeline stages.

This is NOT a sixth stage. It is the module the five stage scripts import so
that the HTTP throttle, the SQLite connection, the HTML stripper and the logging
format exist in exactly one place instead of being copy-pasted five times and
drifting apart.

Contents:
    Config        — environment variables, validated once, with real error messages
    Throttle      — token bucket keeping us under SEC's request-rate ceiling
    sec_get()     — throttled, retrying, correctly-identified HTTP GET
    html_to_text  — stdlib-only HTML stripper
    db()          — SQLite connection with the schema applied
    RunLogger     — writes the `runs` row and prints stage summaries
    log_error()   — append to the `errors` table

Dependencies: requests + the standard library. Nothing else.
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import random
import re
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

import requests

# ─────────────────────────────────────────────────────────────────────────────
# Paths
# ─────────────────────────────────────────────────────────────────────────────

PROJECT_ROOT = Path(__file__).resolve().parent
DATA_DIR = PROJECT_ROOT / "data"
RAW_DIR = DATA_DIR / "raw"
OUTPUT_DIR = DATA_DIR / "output"
SCHEMA_PATH = PROJECT_ROOT / "schema.sql"

DEFAULT_DB_PATH = DATA_DIR / "leads.db"

log = logging.getLogger("pipeline")


# ─────────────────────────────────────────────────────────────────────────────
# Configuration
#
# Everything sensitive comes from the environment. Nothing is hardcoded, and the
# failure mode for a missing variable is a clear instruction rather than a
# confusing traceback several function calls later.
# ─────────────────────────────────────────────────────────────────────────────

APP_NAME = "MaterialWeaknessLeadPipeline/1.0"

_MISSING_EMAIL_HELP = """
SEC_CONTACT_EMAIL is not set.

The SEC requires every automated client to identify itself with a real contact
address in the User-Agent header. They do not verify it, but they throttle or
block traffic that omits it — so use an address you actually own.

    cp .env.example .env
    # edit .env and set SEC_CONTACT_EMAIL=you@example.com
    export $(grep -v '^#' .env | xargs)

Or just, for one shell session:

    export SEC_CONTACT_EMAIL=you@example.com
"""

_MISSING_KEY_HELP = """
ANTHROPIC_API_KEY is not set. Stage 3 needs it to classify filings.

    export ANTHROPIC_API_KEY=sk-ant-...

To exercise Stage 3 without an API key and without spending anything, run it
with --dry-run: the full flow (section extraction, pre-gate, validation,
database writes) executes against a local rule-based scorer for $0.00.
"""


def sec_contact_email() -> str:
    """The contact address SEC requires. Hard-exits with instructions if unset."""
    email = os.environ.get("SEC_CONTACT_EMAIL", "").strip()
    if not email:
        print(_MISSING_EMAIL_HELP, file=sys.stderr)
        sys.exit(2)
    if "@" not in email:
        print(
            f"SEC_CONTACT_EMAIL={email!r} does not look like an email address.",
            file=sys.stderr,
        )
        sys.exit(2)
    return email


def anthropic_api_key(required: bool = True) -> str | None:
    """The Anthropic key. Only Stage 3 needs it, and only when not in dry-run."""
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key and required:
        print(_MISSING_KEY_HELP, file=sys.stderr)
        sys.exit(2)
    return key or None


def user_agent() -> str:
    """
    SEC's stated requirement is a descriptive User-Agent naming the requester
    with a contact address, e.g. 'Sample Company Name AdminContact@example.com'.
    """
    return f"{APP_NAME} {sec_contact_email()}"


def db_path() -> Path:
    return Path(os.environ.get("DB_PATH") or DEFAULT_DB_PATH)


# ─────────────────────────────────────────────────────────────────────────────
# Rate limiting
# ─────────────────────────────────────────────────────────────────────────────

class Throttle:
    """
    A token bucket that caps sustained request rate.

    SEC's documented ceiling is 10 requests/second. We run at 6 to leave
    headroom — going over gets you a temporary IP block, and the pipeline is
    not in a hurry. The lock makes it safe if this is ever threaded; today
    everything is sequential.
    """

    def __init__(self, rate_per_sec: float = 6.0):
        self.min_interval = 1.0 / rate_per_sec
        self._lock = threading.Lock()
        self._last = 0.0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            sleep_for = self._last + self.min_interval - now
            if sleep_for > 0:
                time.sleep(sleep_for)
                now = time.monotonic()
            self._last = now


_THROTTLE = Throttle(rate_per_sec=6.0)
_SESSION: requests.Session | None = None


def _session() -> requests.Session:
    """A single connection-pooled session for the whole process."""
    global _SESSION
    if _SESSION is None:
        s = requests.Session()
        s.headers.update(
            {
                "User-Agent": user_agent(),
                "Accept-Encoding": "gzip, deflate",
            }
        )
        _SESSION = s
    return _SESSION


class SECError(Exception):
    """A request to SEC failed in a way retrying will not fix."""


def sec_get(
    url: str,
    params: dict | None = None,
    *,
    accept: str = "application/json",
    max_retries: int = 4,
    timeout: int = 30,
    stream: bool = False,
) -> requests.Response:
    """
    Throttled GET against an SEC host, with retries on the failures that are
    worth retrying.

    Retries 429 (rate limited) and 5xx (transient) with exponential backoff plus
    jitter. Does NOT retry 4xx — a 404 means the document genuinely is not
    there, and hammering it just wastes our rate budget.
    """
    last_error: Exception | None = None

    for attempt in range(max_retries):
        _THROTTLE.wait()
        try:
            resp = _session().get(
                url,
                params=params,
                headers={"Accept": accept},
                timeout=timeout,
                stream=stream,
            )
        except requests.RequestException as exc:
            # Connection reset, DNS hiccup, read timeout — all worth a retry.
            last_error = exc
            backoff = (2**attempt) + random.uniform(0, 1)
            log.warning("request failed (%s), retrying in %.1fs", exc, backoff)
            time.sleep(backoff)
            continue

        if resp.status_code == 200:
            return resp

        if resp.status_code in (429, 503) or resp.status_code >= 500:
            backoff = (2**attempt) + random.uniform(0, 1)
            log.warning(
                "HTTP %s from %s, retrying in %.1fs (attempt %d/%d)",
                resp.status_code,
                url,
                backoff,
                attempt + 1,
                max_retries,
            )
            time.sleep(backoff)
            last_error = SECError(f"HTTP {resp.status_code}")
            continue

        # 4xx other than 429: permanent. Fail fast and let the caller record it.
        raise SECError(f"HTTP {resp.status_code} for {url}")

    raise SECError(f"giving up on {url} after {max_retries} attempts: {last_error}")


# ─────────────────────────────────────────────────────────────────────────────
# HTML → text, standard library only
# ─────────────────────────────────────────────────────────────────────────────

# Tags whose content is never prose we want.
_SKIP_CONTENT = {"script", "style", "head", "title", "meta", "link"}

# Tags that imply a line break when they open or close. Without this, a table of
# financial data collapses into one unreadable line and our section regexes and
# keyword windows get much worse.
_BLOCK_TAGS = {
    "p", "div", "br", "tr", "td", "th", "table", "li", "ul", "ol",
    "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "hr",
}


class _TextExtractor(HTMLParser):
    """Collects visible text, preserving enough structure to keep prose readable."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_CONTENT:
            self._skip_depth += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in _SKIP_CONTENT:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._skip_depth == 0:
            self.parts.append(data)


# EDGAR filings are full of non-breaking spaces and typographic quotes. Normalising
# them here means every downstream regex can assume plain ASCII whitespace and
# quoting, instead of each one having to handle both forms.
_UNICODE_FIXES = {
    " ": " ",   # non-breaking space — extremely common in EDGAR HTML
    "‘": "'", "’": "'",
    "“": '"', "”": '"',
    "–": "-", "—": "-",
    "…": "...",
}

_WS_RUN = re.compile(r"[ \t\r\f\v]+")
_BLANK_LINES = re.compile(r"\n{3,}")


def html_to_text(raw: str) -> str:
    """
    Strip HTML to plain text using only the standard library.

    Falls back to a regex strip if the parser chokes — EDGAR hosts decades of
    filings and some of the older ones are malformed enough to break a strict
    parser. Getting slightly messy text out beats losing the filing entirely.
    """
    try:
        parser = _TextExtractor()
        parser.feed(raw)
        parser.close()
        text = "".join(parser.parts)
    except Exception as exc:  # noqa: BLE001 — deliberately broad; see docstring
        log.debug("HTML parser failed (%s), falling back to regex strip", exc)
        text = re.sub(r"<[^>]+>", " ", raw)
        text = html.unescape(text)

    for bad, good in _UNICODE_FIXES.items():
        text = text.replace(bad, good)

    text = _WS_RUN.sub(" ", text)
    text = "\n".join(line.strip() for line in text.split("\n"))
    text = _BLANK_LINES.sub("\n\n", text)
    return text.strip()


# 10-K documents routinely run 5-15 MB of HTML. This guard stops a pathological
# filing from exhausting memory; 25 MB is comfortably above the largest real one.
MAX_DOC_BYTES = 25 * 1024 * 1024


def fetch_document_text(url: str) -> str:
    """Download a filing document and return it as plain text."""
    resp = sec_get(url, accept="text/html,application/xhtml+xml", stream=True)

    chunks: list[bytes] = []
    total = 0
    for chunk in resp.iter_content(chunk_size=65536):
        chunks.append(chunk)
        total += len(chunk)
        if total > MAX_DOC_BYTES:
            log.warning("document exceeded %d bytes, truncating: %s", MAX_DOC_BYTES, url)
            break
    raw_bytes = b"".join(chunks)

    # EDGAR is mostly latin-1/utf-8; errors="replace" guarantees we always get a
    # string rather than raising on one stray byte in a multi-megabyte document.
    raw = raw_bytes.decode(resp.encoding or "utf-8", errors="replace")

    # Plain-text filings (older 8-Ks especially) have no tags to strip.
    if "<" not in raw[:2000]:
        return raw.strip()
    return html_to_text(raw)


# ─────────────────────────────────────────────────────────────────────────────
# Database
# ─────────────────────────────────────────────────────────────────────────────

def db(path: Path | None = None) -> sqlite3.Connection:
    """
    Open the pipeline database with the schema applied.

    The schema is idempotent (CREATE TABLE IF NOT EXISTS), so applying it on
    every connection means there is no separate 'init' step that can be skipped
    or forgotten, and a fresh checkout works on the first command you run.
    """
    target = Path(path) if path else db_path()
    target.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(target, timeout=30.0)
    conn.row_factory = sqlite3.Row
    # WAL lets you run `sqlite3 data/leads.db "select ..."` in another terminal
    # while a stage is mid-run, instead of getting 'database is locked'.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA_PATH.read_text())
    conn.commit()
    return conn


def utcnow() -> str:
    """ISO-8601 UTC timestamp. One format everywhere, sortable as a string."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log_error(
    conn: sqlite3.Connection,
    stage: str,
    error_type: str,
    message: str,
    *,
    accession: str | None = None,
    doc_name: str | None = None,
    model: str | None = None,
    raw_response: str | None = None,
) -> None:
    """
    Record a failure and move on.

    The pipeline's rule is that one bad record never aborts a run: a malformed
    model response, a 404 on a document, or a validation failure lands here with
    enough context to diagnose later, and the loop continues to the next record.
    """
    # Idempotency: one row per (stage, record, model, error type). Without this,
    # every re-run appended a fresh copy of the same failure (caught when a full
    # re-run doubled the table from 35 to 70 rows). Replace the old row instead.
    conn.execute(
        """
        DELETE FROM errors
        WHERE stage = ? AND error_type = ?
          AND IFNULL(accession, '') = IFNULL(?, '')
          AND IFNULL(doc_name, '')  = IFNULL(?, '')
          AND IFNULL(model, '')     = IFNULL(?, '')
        """,
        (stage, error_type, accession, doc_name, model),
    )
    conn.execute(
        """
        INSERT INTO errors (stage, accession, doc_name, model, error_type,
                            message, raw_response, occurred_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (stage, accession, doc_name, model, error_type, message,
         (raw_response or "")[:20000], utcnow()),
    )
    conn.commit()
    log.warning("[%s] %s: %s (%s)", stage, error_type, message, accession or "-")


class RunLogger:
    """
    Records one row in `runs` per script invocation.

    Used as a context manager so the row is closed out with the right status
    whether the stage finishes, raises, or is interrupted — which is what lets
    Stage 5 report the funnel from recorded facts rather than guesswork.
    """

    def __init__(self, conn: sqlite3.Connection, stage: str, args: argparse.Namespace):
        self.conn = conn
        self.stage = stage
        self.args = vars(args)
        self.run_id: int | None = None
        self.records_in = 0
        self.records_out = 0
        self.cost_usd = 0.0
        self.status = "ok"
        self.notes = ""

    def __enter__(self) -> "RunLogger":
        cur = self.conn.execute(
            "INSERT INTO runs (stage, started_at, args_json, status) VALUES (?, ?, ?, ?)",
            (self.stage, utcnow(), json.dumps(self.args, default=str), "running"),
        )
        self.conn.commit()
        self.run_id = cur.lastrowid
        log.info("=== stage: %s (run %d) ===", self.stage, self.run_id)
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is KeyboardInterrupt:
            self.status = "interrupted"
        elif exc_type is not None:
            self.status = "failed"
            self.notes = f"{exc_type.__name__}: {exc}"
        self.conn.execute(
            """
            UPDATE runs SET finished_at = ?, records_in = ?, records_out = ?,
                            cost_usd = ?, status = ?, notes = ?
            WHERE run_id = ?
            """,
            (utcnow(), self.records_in, self.records_out, self.cost_usd,
             self.status, self.notes, self.run_id),
        )
        self.conn.commit()
        log.info(
            "=== %s finished: %s | in=%d out=%d%s ===",
            self.stage, self.status, self.records_in, self.records_out,
            f" cost=${self.cost_usd:.4f}" if self.cost_usd else "",
        )
        return False  # never swallow the exception


# ─────────────────────────────────────────────────────────────────────────────
# CLI and logging helpers shared by every stage
# ─────────────────────────────────────────────────────────────────────────────

def base_parser(description: str) -> argparse.ArgumentParser:
    """Flags every stage shares, so `--limit` and `--verbose` mean the same thing."""
    p = argparse.ArgumentParser(
        description=description,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--limit", type=int, default=None,
        help="process at most N records — use this to test on 10 first",
    )
    p.add_argument("--verbose", "-v", action="store_true", help="debug logging")
    p.add_argument("--db", default=None, help="override the database path")
    return p


def setup_logging(verbose: bool = False) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s  %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )
    # requests/urllib3 chatter drowns out our own progress lines at DEBUG.
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def ensure_dirs() -> None:
    for d in (DATA_DIR, RAW_DIR, OUTPUT_DIR):
        d.mkdir(parents=True, exist_ok=True)


# ─────────────────────────────────────────────────────────────────────────────
# Project-wide LLM spend cap
#
# The original cap (--max-spend) applied per run. With several paid stages that
# would let each stage spend its own $2. The ledger in `runs` already records
# every stage's cost, so the cap is now cumulative: every paid stage checks
# (everything spent before this run) + (this run so far) + (next call) against it.
# ─────────────────────────────────────────────────────────────────────────────

DEFAULT_PROJECT_CAP = 2.00


def spend_total(conn: sqlite3.Connection) -> float:
    """Dollars spent on LLM calls by every stage, across every past run."""
    return float(conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM runs").fetchone()[0])


# ─────────────────────────────────────────────────────────────────────────────
# Human-review bar (Stage 8)
#
# Two different thresholds exist on purpose:
#   - classify.py escalates Haiku -> Sonnet below 0.9 (the cheap model is unsure).
#   - review.py sends a lead to a person only if the FINAL confidence, after Sonnet
#     has looked, is still below REVIEW_THRESHOLD.
# On this dataset both models topped out at 0.75 because the evidence is thin
# (headcount and revenue, little data-team signal), so a 0.9 review bar flagged all
# 15 leads. 0.7 keeps the 0.60 leads, the ones where the models disagree or are least
# sure, in front of a person. Override with the REVIEW_THRESHOLD environment variable.
# ─────────────────────────────────────────────────────────────────────────────

REVIEW_THRESHOLD = float(os.environ.get("REVIEW_THRESHOLD", "0.7"))
