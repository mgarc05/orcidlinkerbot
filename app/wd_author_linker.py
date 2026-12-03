#!/usr/bin/env python3
"""
wd_author_linker.py - turn Wikidata "author name string" (P2093) statements
into "author" (P50) statements, using ORCIDs that publishers deposited with
Crossref, and write the edits as QuickStatements 3 (V1 syntax) batch files.

Approach (author-first). Each step is run separately, when you choose:
  0. refresh-orcids  Download every Wikidata item with an ORCID (P496) from
                     QLever. ORCIDs found on 2+ items are written to a report
                     and never used.
  1. harvest         "Find candidates": for the next N ORCIDs, ask Crossref for
                     every work that carries that ORCID. Each (author, DOI,
                     author position) becomes a "candidate".
  2. verify          "Verify candidates": map DOIs to Wikidata papers (QLever),
                     read the paper and author items (QLever in bulk, or the
                     Wikidata API),
                     optionally check OpenAlex for a contradicting ORCID and run
                     all checks. Candidates that pass become "verified matches".
                     No commands are written.
  3. generate        "Write QuickStatements": re-read the papers live from
                     Wikidata, re-run the checks, and write commands for the
                     verified matches you select (new ones, ones written before,
                     or the contents of one earlier file).

Every decision (verified or skipped, with a reason) is stored in a local SQLite
database, every paper visited is logged with its revision ID, and every time a
match is written to a file is recorded.

Requirements:  Python 3.9+,  pip install requests   (tqdm optional, for nicer
progress bars).

Most people use the window (linker_gui.pyw). Command-line examples, run from
the program folder:
  python app/wd_author_linker.py selftest
  python app/wd_author_linker.py refresh-orcids
  python app/wd_author_linker.py harvest --orcids 2000
  python app/wd_author_linker.py harvest --dump "D:/crossref/March 2026 Public Data File"
  python app/wd_author_linker.py verify --max-papers 2000
  python app/wd_author_linker.py generate --select new
  python app/wd_author_linker.py longrun --until 07:00 --steps harvest,verify
  python app/wd_author_linker.py stats

Upload the generated qs3_batch_*.txt in QuickStatements 3 (New batch -> V1,
File upload) with "Combine commands" switched ON, so each paper is one edit.
"""

# ============================================================================
# CONFIGURATION - edit these
# ============================================================================

# Required. Used in the User-Agent and for Crossref/OpenAlex "polite pools".
CONTACT_EMAIL = "you@example.org"
WIKIDATA_USERNAME = "YourUsername"

# Optional keys. Leave as "" if you don't have them.
CROSSREF_PLUS_TOKEN = ""   # Crossref Metadata Plus token (paid; not needed)
OPENALEX_API_KEY = ""      # OpenAlex API key (raises your daily allowance)

TOOL_NAME = "AuthorStringLinker"
TOOL_VERSION = "0.1"

# Where things are written. Relative paths are relative to the program folder
# (the folder that contains linker_gui.pyw and the app/ folder).
DB_PATH = "data/linker.sqlite3"
OUTPUT_DIR = "output"                # QuickStatements files; reports go in output/reports

# Seconds to wait between requests to each service (single-threaded).
CROSSREF_DELAY = 1.5      # also safe for Crossref's public pool (1 list request/s)
OPENALEX_DELAY = 0.5
WIKIDATA_DELAY = 1.0
WDQS_DELAY = 1.0          # Wikimedia's query service (one request at a time)
QLEVER_DELAY = 3.0        # qlever.dev, only when USE_QLEVER_DEV is on
WIKIDATA_MAXLAG = 5          # https://www.mediawiki.org/wiki/Manual:Maxlag_parameter
HTTP_TIMEOUT = 120
HTTP_RETRIES = 5
RATE_LIMIT_RETRIES = 6     # 429 waits without a Retry-After: Wikimedia 5, 10, 20, 40, 80,
                           # 160 s (its rules: at least 5 s, then back off); others
                           # 1, 2, 4, 8, 15, 15 minutes; then stop
RECOVER_AFTER = 10          # successes in a row before a 429 slowdown is halved
REQUEST_REPORT_EVERY = 60   # seconds between "N requests OK" lines per service
SAFETY_FACTOR = 2.0        # stay at half of a service's advertised rate limit

# Batch sizes.
DUMP_WORKERS = 0                   # processes reading a Crossref data file; 0 = automatic
CROSSREF_ORCIDS_PER_REQUEST = 50   # ORCID filters are OR-ed by Crossref
CROSSREF_ROWS = 1000               # works per page; lowered automatically when
                                   # Crossref says a page is too large
QLEVER_DOIS_PER_QUERY = 5000      # DOIs or papers per query (~2 s); Wikimedia's service
                                   # gets them in parts small enough for it to accept
WIKIDATA_IDS_PER_REQUEST = 50      # wbgetentities maximum for normal users
OPENALEX_DOIS_PER_REQUEST = 50

# Don't re-check an ORCID, a DOI mapping or a skipped candidate more often than
# this, and don't generate a second edit for a paper within this window.
RECHECK_DAYS = 30

# Strictness.
REQUIRE_AUTHENTICATED_ORCID = False  # only use ORCIDs Crossref marks authenticated
REQUIRE_ORDINAL = True               # the string must carry a series ordinal (P1545)
USE_OPENALEX_VETO = True             # skip if OpenAlex shows a different ORCID there
VERIFY_WITH_QLEVER = True            # step 2 reads papers and authors in bulk through a
                                     # QLever query service (step 3 always reads live
                                     # Wikidata before writing)
USE_QLEVER_DEV = False               # query qlever.dev instead of Wikimedia's own QLever
                                     # service (query-next / query-scholarly-next)
ALLOW_DROPPED_SECOND_SURNAME = True  # "M. Husar" ~ "Mateo Husar Garcia"
REQUIRE_HUMAN = True                 # author item must be instance of human (Q5)

# Output.
MAX_PAPERS_PER_FILE = 2000
# {orcid} is filled in. Keep it short: QS3 joins summaries of combined commands.
EDIT_SUMMARY = "author name string to author item, Crossref ORCID {orcid}"
# QuickStatements 3 rejects SWITCH_PROPERTY_AND_VALUE from P2093 (string) to P50
# (item) because of a bug in its type check. When True, "Write QuickStatements"
# instead removes the string statement by its ID and adds a new P50 statement
# that restates every qualifier, reference and the rank. Statements that can't
# be restated exactly are skipped. The new statement gets a new ID.
QS3_SWITCH_WORKAROUND = False

# ============================================================================

import argparse
import csv
import functools
import gzip
import io
import json
import multiprocessing
import os
import re
import sqlite3
import sys
import threading
import time
import unicodedata
import zipfile
from datetime import datetime, timedelta, timezone

try:
    import requests
except ImportError:  # pragma: no cover
    sys.exit("This script needs the 'requests' package: pip install requests")

CROSSREF_API = "https://api.crossref.org/works"
OPENALEX_API = "https://api.openalex.org/works"
WIKIDATA_API = "https://www.wikidata.org/w/api.php"
QLEVER_API = "https://qlever.dev/api/wikidata"
# Wikimedia's QLever service. Since the 2025 graph split, scholarly articles are
# in their own graph; everything else (people, books, ...) is in "main".
# https://www.wikidata.org/wiki/Wikidata:SPARQL_query_service/WDQS_graph_split
WDQS_API = {"main": "https://query-next.wikidata.org/sparql",
            "scholarly": "https://query-scholarly-next.wikidata.org/sparql"}
WDQS_MAX_BODY = 45_000   # bytes; a 64 kB request is refused (HTTP 413), 48 kB is fine
WIKIMEDIA_KEYS = {"wdqs", "wikidata"}   # services under Wikimedia's rate-limit rules

# ----------------------------------------------------------------------------
# Settings file (shared by the command line and the window)
# ----------------------------------------------------------------------------
# Values saved in linker_settings.json (next to where you run the program)
# override the defaults in the configuration block above.

APP_DIR = os.path.dirname(os.path.abspath(__file__))
# Program folder: the parent of app/ (or this file's folder if it isn't in app/)
BASE_DIR = os.path.dirname(APP_DIR) if os.path.basename(APP_DIR) == "app" else APP_DIR
DATA_DIR = os.path.join(BASE_DIR, "data")
SETTINGS_FILE = os.path.join(DATA_DIR, "linker_settings.json")


def in_base(path):
    """Resolve a path from the settings relative to the program folder."""
    return path if os.path.isabs(path) else os.path.join(BASE_DIR, path)


def db_path():
    return in_base(DB_PATH)


def output_dir():
    return in_base(OUTPUT_DIR)


def reports_dir():
    return os.path.join(output_dir(), "reports")


def ensure_dir(path):
    os.makedirs(path, exist_ok=True)
    return path


SETTING_NAMES = [
    "CONTACT_EMAIL", "WIKIDATA_USERNAME", "CROSSREF_PLUS_TOKEN", "OPENALEX_API_KEY",
    "DB_PATH", "OUTPUT_DIR",
    "CROSSREF_DELAY", "OPENALEX_DELAY", "WIKIDATA_DELAY", "WDQS_DELAY", "QLEVER_DELAY",
    "WIKIDATA_MAXLAG", "HTTP_TIMEOUT", "HTTP_RETRIES", "RATE_LIMIT_RETRIES", "RECOVER_AFTER",
    "SAFETY_FACTOR",
    "CROSSREF_ORCIDS_PER_REQUEST", "CROSSREF_ROWS", "DUMP_WORKERS", "QLEVER_DOIS_PER_QUERY",
    "WIKIDATA_IDS_PER_REQUEST", "OPENALEX_DOIS_PER_REQUEST",
    "RECHECK_DAYS", "REQUIRE_AUTHENTICATED_ORCID", "REQUIRE_ORDINAL", "USE_OPENALEX_VETO",
    "VERIFY_WITH_QLEVER", "USE_QLEVER_DEV",
    "ALLOW_DROPPED_SECOND_SURNAME", "REQUIRE_HUMAN",
    "MAX_PAPERS_PER_FILE", "EDIT_SUMMARY", "QS3_SWITCH_WORKAROUND",
]
DEFAULTS = {name: globals()[name] for name in SETTING_NAMES}


def coerce_setting(name, value):
    """Convert value to the type of the setting's default; raises ValueError."""
    default = DEFAULTS[name]
    if isinstance(default, bool):
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if isinstance(default, int):
        return int(str(value).strip())
    if isinstance(default, float):
        return float(str(value).strip())
    return str(value)


def current_settings():
    return {name: globals()[name] for name in SETTING_NAMES}


def apply_settings(values):
    for name, value in values.items():
        if name in DEFAULTS:
            globals()[name] = coerce_setting(name, value)


def load_settings(path=None):
    """Apply saved settings; returns the whole file (including window options)."""
    if path is None or os.path.abspath(path) == SETTINGS_FILE:
        migrate_layout()
    path = path or SETTINGS_FILE
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if data.get("settings_version", 1) < SETTINGS_VERSION and path == SETTINGS_FILE:
        # older versions saved every setting; drop those still at an old default
        # so new defaults (e.g. CROSSREF_ROWS 100 -> 1000) take effect
        for name, old in PREVIOUS_DEFAULTS.items():
            if name in data and data[name] in old:
                del data[name]
        for name in list(data):
            if name in DEFAULTS and data[name] == DEFAULTS[name]:
                del data[name]
        data["settings_version"] = SETTINGS_VERSION
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    apply_settings({k: v for k, v in data.items() if k in DEFAULTS})
    return data


SETTINGS_VERSION = 4
PREVIOUS_DEFAULTS = {"CROSSREF_ROWS": (100,), "DB_PATH": ("linker.sqlite3",),
                     "QLEVER_DOIS_PER_QUERY": (500,), "CROSSREF_ORCIDS_PER_REQUEST": (20,)}


def save_settings(extra=None, path=None):
    path = path or SETTINGS_FILE
    data = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    # store only settings that differ from the defaults, so improved defaults
    # in a future version still take effect
    for name, value in current_settings().items():
        if value == DEFAULTS[name]:
            data.pop(name, None)
        else:
            data[name] = value
    data.update(extra or {})
    data["settings_version"] = SETTINGS_VERSION
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


REPORT_FILES = ("duplicate_orcids.txt", "duplicate_dois.txt", "paper_log.txt", "decisions.txt")
OLD_DEFAULTS = {"DB_PATH": ("linker.sqlite3",)}


def migrate_layout():
    """Move files from the old flat layout (everything in one folder) into
    data/ and output/reports/. Runs at start-up; does nothing once done."""
    moved = []

    def move(src, dst):
        if os.path.exists(src) and not os.path.exists(dst):
            ensure_dir(os.path.dirname(dst))
            os.replace(src, dst)
            moved.append(f"{os.path.relpath(src, BASE_DIR)} -> {os.path.relpath(dst, BASE_DIR)}")

    try:
        move(os.path.join(BASE_DIR, "linker_settings.json"), SETTINGS_FILE)
        data = {}
        if os.path.exists(SETTINGS_FILE):
            with open(SETTINGS_FILE, encoding="utf-8") as f:
                data = json.load(f)
        # database: old default name in the program folder -> data/
        old_db = data.get("DB_PATH", "linker.sqlite3")
        if old_db in OLD_DEFAULTS["DB_PATH"]:
            src = os.path.join(BASE_DIR, old_db)
            dst = in_base(DEFAULTS["DB_PATH"])
            if os.path.exists(src) and not os.path.exists(dst):
                for suffix in ("-wal", "-shm", ""):   # main file last
                    move(src + suffix, dst + suffix)
            if "DB_PATH" in data:
                data.pop("DB_PATH")
                with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2)
        # reports: output/ -> output/reports/, error log -> data/
        out = in_base(data.get("OUTPUT_DIR", DEFAULTS["OUTPUT_DIR"]))
        for name in REPORT_FILES:
            move(os.path.join(out, name), os.path.join(out, "reports", name))
        move(os.path.join(out, "http_errors.txt"), os.path.join(DATA_DIR, "http_errors.txt"))
        move(os.path.join(out, "orcid_holders_download.csv"),
             os.path.join(DATA_DIR, "orcid_holders_download.csv"))
    except PermissionError as e:
        raise UserError(f"Could not move {e.filename} into the new folder layout; it is "
                        "probably open in another window of this program. Close the other "
                        "window and start again.")
    for m in moved:
        print(f"Moved {m}", flush=True)
    return moved


def user_agent():
    # Wikimedia's User-Agent policy: name/version (contact) library/version,
    # with "bot" in it for automated clients.
    return (f"{TOOL_NAME}Bot/{TOOL_VERSION} "
            f"(https://www.wikidata.org/wiki/User:{WIKIDATA_USERNAME}; "
            f"mailto:{CONTACT_EMAIL}) python-requests/{requests.__version__}")


# ----------------------------------------------------------------------------
# Stopping: a Stop button / Ctrl+C / a deadline for long runs
# ----------------------------------------------------------------------------

STOP = threading.Event()   # set() to ask the current job to stop safely
DEADLINE = None            # epoch seconds; long runs stop when it passes
PROGRESS_HOOK = None       # callable(desc, n, total, unit, postfix) for the window
OVERALL_HOOK = None        # callable(text, done, total): the long run's bar over all ORCIDs


class StopRequested(Exception):
    pass


class UserError(Exception):
    """A problem the user has to fix (shown without a traceback)."""


def check_stop():
    if STOP.is_set():
        raise StopRequested("stopped by user")
    if DEADLINE is not None and time.time() >= DEADLINE:
        raise StopRequested("time limit reached")


def pause(seconds):
    """Sleep that wakes up for the Stop button and the deadline."""
    end = time.time() + seconds
    while True:
        check_stop()
        left = end - time.time()
        if left <= 0:
            return
        if DEADLINE is not None and DEADLINE < end:
            # the wait would run past the deadline: stop now instead
            raise StopRequested("time limit reached")
        STOP.wait(min(left, 1.0))


def log(msg=""):
    print(msg, flush=True)


# ----------------------------------------------------------------------------
# Small utilities
# ----------------------------------------------------------------------------

def utcnow():
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def cutoff_iso():
    return iso(utcnow() - timedelta(days=RECHECK_DAYS))


def chunks(seq, n):
    seq = list(seq)
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


class Progress:
    """tqdm if available, otherwise a minimal text progress bar."""

    def __init__(self, total=None, desc="", unit="it"):
        self.total, self.desc, self.unit, self.n = total, desc, unit, 0
        self._last = 0.0
        self.postfix = ""
        self._bar = None
        if PROGRESS_HOOK is not None:
            PROGRESS_HOOK(desc, 0, total, unit, "")
            return
        try:
            from tqdm import tqdm
            self._bar = tqdm(total=total, desc=desc, unit=unit)
        except ImportError:
            self._bar = None

    def update(self, k=1):
        self.n += k
        if PROGRESS_HOOK is not None:
            PROGRESS_HOOK(self.desc, self.n, self.total, self.unit, self.postfix)
            return
        if self._bar is not None:
            self._bar.update(k)
            return
        now = time.time()
        if now - self._last < 0.5 and (self.total is None or self.n < self.total):
            return
        self._last = now
        if self.total:
            frac = min(self.n / self.total, 1.0)
            bar = "#" * int(30 * frac)
            sys.stderr.write(f"\r{self.desc} [{bar:<30}] {self.n}/{self.total} {self.unit}")
        else:
            sys.stderr.write(f"\r{self.desc} {self.n} {self.unit}")
        sys.stderr.flush()

    def set_postfix(self, text):
        self.postfix = text
        if PROGRESS_HOOK is not None:
            PROGRESS_HOOK(self.desc, self.n, self.total, self.unit, text)
            return
        if self._bar is not None:
            self._bar.set_postfix_str(text)

    def close(self):
        if PROGRESS_HOOK is not None:
            return
        if self._bar is not None:
            self._bar.close()
        else:
            sys.stderr.write("\n")


def norm_orcid(value):
    """'https://orcid.org/0000-0002-1825-009x' -> '0000-0002-1825-009X'."""
    if not value:
        return None
    m = re.search(r"(\d{4}-\d{4}-\d{4}-\d{3}[\dXx])", value)
    return m.group(1).upper() if m else None


def qid_from_iri(iri):
    m = re.search(r"(Q\d+)$", iri.strip())
    return m.group(1) if m else None


# ----------------------------------------------------------------------------
# HTTP with per-host politeness
# ----------------------------------------------------------------------------

class ServiceError(Exception):
    pass


class QueryTimedOut(ServiceError):
    """QLever stopped the query at its time limit (it answers HTTP 429 with
    "Operation timed out"; not a rate limit). Asking for less helps."""


class RequestTooLarge(ServiceError):
    """The server refused the request itself as too large (HTTP 413)."""


class ResponseTooLarge(ServiceError):
    """Crossref could not build the response (internal 100 MB buffer limit).
    `size` and `limit` are the byte counts from Crossref's message, if given."""

    def __init__(self, msg, size=0, limit=0):
        super().__init__(msg)
        self.size, self.limit = size, limit

    def smaller_rows(self, rows):
        """A page size that should fit, judging by how far over the limit this one was."""
        if self.size and self.limit:
            guess = int(rows * self.limit / self.size * 0.7)
        else:
            guess = rows // 4
        return max(MIN_CROSSREF_ROWS, min(guess, rows // 2))


def _size(n):
    if n >= 1e5:
        return f"{n / 1e6:.1f} MB"
    return f"{n / 1e3:.0f} kB" if n >= 1e3 else f"{n} bytes"


class Http:
    """Single-threaded HTTP with a minimum gap per service. For services that
    report their limits in headers (Crossref), the gap is widened to stay well
    under the reported limit; every 429 doubles the gap for the rest of the run."""

    def __init__(self):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = user_agent()
        self.last = {}       # key -> time the previous request finished
        self.floor = {}      # key -> gap required by the service's rate-limit headers
        self.slow = {}       # key -> extra gap after 429s; shrinks again after successes
        self.ok_streak = {}  # key -> successful requests since the last change
        self.announced = set()
        self.tally = {}      # key -> [requests OK, seconds, bytes, since] for the periodic line

    @staticmethod
    def say(msg):
        """A line in the log; on the command line, start it below any progress bar."""
        sys.stderr.write(("" if PROGRESS_HOOK is not None else "\n") + msg + "\n")

    def _report_success(self, key, r, secs, kw, attempt, n429):
        size = 0 if kw.get("stream") else len(r.content)
        first = key not in self.tally
        t = self.tally.setdefault(key, [0, 0.0, 0, time.time()])
        if first:
            self.say(f"[{key}] connected: first request OK ({secs:.1f}s"
                     + (f", {_size(size)})" if size else ")"))
        elif attempt > 1:
            tries = (f"{n429} rate-limit wait{'s' if n429 != 1 else ''}" if n429 else
                     f"{attempt - 1} retr{'ies' if attempt > 2 else 'y'}")
            self.say(f"[{key}] request OK again after {tries} ({secs:.1f}s); continuing")
        t[0] += 1
        t[1] += secs
        t[2] += size
        if time.time() - t[3] >= REQUEST_REPORT_EVERY:
            self.flush_report(key)

    def flush_report(self, key=None):
        """Log how many requests succeeded since the last such line."""
        for k in ([key] if key else list(self.tally)):
            n, secs, size, since = self.tally.get(k, (0, 0, 0, 0))
            if n:
                mins = (time.time() - since) / 60
                when = f"{mins:.0f} min" if mins >= 1 else f"{mins * 60:.0f}s"
                self.say(f"[{k}] {n} request{'s' if n != 1 else ''} OK in the last {when} "
                         f"(average {secs / n:.1f}s"
                         + (f", {_size(size)} received)" if size else ")"))
            if k in self.tally:
                self.tally[k] = [0, 0.0, 0, time.time()]

    def gap(self, key, delay):
        return max(delay, self.floor.get(key, 0), self.slow.get(key, 0))

    def _recover(self, key, delay):
        """After RECOVER_AFTER successes in a row, halve the 429 penalty."""
        if not self.slow.get(key):
            return
        self.ok_streak[key] = self.ok_streak.get(key, 0) + 1
        if self.ok_streak[key] < RECOVER_AFTER:
            return
        self.ok_streak[key] = 0
        base = max(delay, self.floor.get(key, 0))
        self.slow[key] = self.slow[key] / 2 if self.slow[key] / 2 > base else 0
        sys.stderr.write(f"[{key}] no rate limiting for a while; now waiting "
                         f"{self.gap(key, delay):.1f}s between requests\n")

    def _wait(self, key, delay):
        elapsed = time.time() - self.last.get(key, 0)
        if elapsed < self.gap(key, delay):
            pause(self.gap(key, delay) - elapsed)

    def _learn(self, key, delay, r):
        lim = r.headers.get("x-rate-limit-limit", "")
        ivl = r.headers.get("x-rate-limit-interval", "")
        m = re.match(r"(\d+)s$", ivl)
        if lim.isdigit() and int(lim) > 0 and m:
            safe = SAFETY_FACTOR * int(m.group(1)) / int(lim)
            self.floor[key] = safe
        if key not in self.announced and (lim or "x-api-pool" in r.headers):
            self.announced.add(key)
            pool = r.headers.get("x-api-pool", "?")
            sys.stderr.write(f"[{key}] pool: {pool}; limit {lim or '?'} per {ivl or '?'}; "
                             f"waiting {self.gap(key, delay):.1f}s between requests\n")
            if key == "crossref" and pool.startswith("public"):
                sys.stderr.write("[crossref] WARNING: requests are going to the PUBLIC pool, "
                                 "not the polite pool. Check CONTACT_EMAIL.\n")

    def _log_error(self, key, r):
        hdrs = {k: v for k, v in r.headers.items()
                if k.lower().startswith("x-") or k.lower() == "retry-after"}
        with open(os.path.join(ensure_dir(DATA_DIR), "http_errors.txt"), "a", encoding="utf-8") as f:
            f.write(f"{iso(utcnow())}\t{key}\tHTTP {r.status_code}\t{r.url[:300]}\t"
                    f"{json.dumps(hdrs)}\t{r.text[:300]!r}\n")

    def _log_exception(self, key, url, err):
        with open(os.path.join(ensure_dir(DATA_DIR), "http_errors.txt"), "a", encoding="utf-8") as f:
            f.write(f"{iso(utcnow())}\t{key}\t{err[:300]}\t{url[:300]}\t\t\n")

    def request(self, key, delay, method, url, **kw):
        kw.setdefault("timeout", HTTP_TIMEOUT)
        backoff, n429, attempt, err = 5, 0, 0, ""
        while True:
            attempt += 1
            check_stop()
            self._wait(key, delay)
            started = time.time()
            try:
                r = self.session.request(method, url, **kw)
            except requests.RequestException as e:
                err, r = f"{type(e).__name__}: {e}", None
                self._log_exception(key, url, err)
            finally:
                self.last[key] = time.time()
            if r is not None:
                if r.status_code == 200:
                    self._learn(key, delay, r)
                    self._report_success(key, r, time.time() - started, kw, attempt, n429)
                    self._recover(key, delay)
                    return r
                err = f"HTTP {r.status_code}"
                if r.status_code != 429:
                    self._log_error(key, r)
                if r.status_code == 500 and "ContentTooLongException" in r.text[:2000]:
                    m = re.search(r"too long \[(\d+)\].*?limit \[(\d+)\]", r.text[:2000])
                    raise ResponseTooLarge(f"{key}: response too large for the server",
                                           *(map(int, m.groups()) if m else ()))
                if r.status_code == 413:
                    raise RequestTooLarge(f"{key}: the request is larger than the server accepts")
                if r.status_code not in (429, 500, 502, 503, 504):
                    raise ServiceError(f"{key}: {err} for {r.url[:200]}")
                if r.status_code == 429 and "Operation timed out" in r.text[:500]:
                    raise QueryTimedOut(f"{key}: the query took longer than the server allows")
                if r.status_code == 429:
                    n429 += 1
                    self._log_error(key, r)
                    self.slow[key] = min(self.gap(key, delay) * 2, 60)
                    self.ok_streak[key] = 0
                    ra = r.headers.get("Retry-After", "").strip()
                    first = 5 if key in WIKIMEDIA_KEYS else 60
                    wait = int(ra) if ra.isdigit() else min(first * 2 ** (n429 - 1), 900)
                    if n429 > RATE_LIMIT_RETRIES:
                        raise ServiceError(f"{key}: still rate-limited after {n429} waits; "
                                           f"details in {os.path.join(DATA_DIR, 'http_errors.txt')}")
                    sys.stderr.write(f"\n[{key}] HTTP 429: the service is busy or asked us to "
                                     f"slow down. Nothing is wrong; waiting {wait}s, then "
                                     f"retrying automatically (wait {n429} of at most "
                                     f"{RATE_LIMIT_RETRIES}) with {self.gap(key, delay):.1f}s "
                                     f"between requests.\n")
                    pause(wait)
                    continue
            if attempt >= HTTP_RETRIES:
                raise ServiceError(f"{key}: gave up after {attempt} attempts ({err})")
            ra = (r.headers.get("Retry-After", "") if r is not None else "").strip()
            wait = max(backoff, int(ra)) if ra.isdigit() else backoff
            sys.stderr.write(f"\n[{key}] {err}; retrying in {wait}s\n")
            pause(wait)
            backoff = min(backoff * 2, 300)


# ----------------------------------------------------------------------------
# Name matching
# ----------------------------------------------------------------------------

_SPECIAL = str.maketrans({
    "ß": "ss", "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE", "ø": "o", "Ø": "O",
    "ł": "l", "Ł": "L", "đ": "d", "Đ": "D", "ð": "d", "Ð": "D", "þ": "th",
    "Þ": "TH", "ı": "i", "ħ": "h", "Ħ": "H",
})
_APOSTROPHES = "'’ʼ`´‘"
_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "junior", "senior"}


def is_latin(name):
    """True if every letter in the name is a Latin-script letter."""
    has_letter = False
    for ch in name:
        if ch.isalpha():
            has_letter = True
            if "LATIN" not in unicodedata.name(ch, ""):
                return False
    return has_letter


def fold(text):
    """Case- and diacritic-insensitive form, letters only."""
    text = text.translate(_SPECIAL)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return "".join(c for c in text.casefold() if c.isalpha())


def _raw_tokens(part):
    """Split on whitespace and hyphens; keep periods attached so initials are
    recognisable. 'J.A.' -> ['J.', 'A.']"""
    for a in _APOSTROPHES:
        part = part.replace(a, "")
    part = re.sub(r"\.(?=\S)", ". ", part)
    return [t for t in re.split(r"[\s\-‐‑‒–]+", part) if fold(t)]


def _is_initial(tok, all_caps_name):
    letters = fold(tok)
    if len(letters) == 1:
        return True
    # 'JA' style block (2-3 capitals, no period), unless the whole name is caps
    return (not all_caps_name and 2 <= len(letters) <= 3 and tok.isupper()
            and "." not in tok)


def _given_units(tokens, all_caps_name):
    units = []
    for t in tokens:
        letters = fold(t)
        if _is_initial(t, all_caps_name):
            units.extend(("i", c) for c in letters)
        else:
            units.append(("f", letters))
    return units


def _strip_suffixes(tokens):
    while tokens and fold(tokens[-1]) in _SUFFIXES:
        tokens = tokens[:-1]
    return tokens


def name_splits(name):
    """All plausible (given_units, family_tokens) readings of a name string.
    Cached: papers with thousands of authors compare the same names often."""
    return _name_splits(name)


@functools.lru_cache(maxsize=500_000)
def _name_splits(name):
    name = name.strip()
    letters = [c for c in name if c.isalpha()]
    all_caps = bool(letters) and all(c.isupper() for c in letters)
    out = []
    if "," in name:
        family, given = name.split(",", 1)
        given_toks = _strip_suffixes(_raw_tokens(given.replace(",", " ")))
        fam_toks = _strip_suffixes(_raw_tokens(family))
        if given_toks and fam_toks:
            out.append((tuple(_given_units(given_toks, all_caps)),
                        tuple(fold(t) for t in fam_toks)))
        return tuple(out)
    toks = _strip_suffixes(_raw_tokens(name))
    if len(toks) < 2:
        return ()
    # "Given ... Family" with the family name being the last k full words
    for k in range(1, len(toks)):
        fam, giv = toks[-k:], toks[:-k]
        if any(_is_initial(t, all_caps) for t in fam):
            continue
        out.append((tuple(_given_units(giv, all_caps)), tuple(fold(t) for t in fam)))
    # "Family INITIALS" (PubMed style: 'Smith JA', 'Smith J. A.')
    j = len(toks)
    while j > 0 and _is_initial(toks[j - 1], all_caps):
        j -= 1
    if 0 < j < len(toks):
        fam = toks[:j]
        if not any(_is_initial(t, all_caps) for t in fam):
            out.append((tuple(_given_units(toks[j:], all_caps)),
                        tuple(fold(t) for t in fam)))
    return tuple(out)


def crossref_split(given, family):
    letters = [c for c in (given + family) if c.isalpha()]
    all_caps = bool(letters) and all(c.isupper() for c in letters)
    g = _raw_tokens(given or "")
    f = _strip_suffixes(_raw_tokens(family or ""))
    if not g or not f:
        return []
    return [(_given_units(g, all_caps), tuple(fold(t) for t in f))]


def _unit_ok(a, b):
    if a[0] == "f" and b[0] == "f":
        return a[1] == b[1]
    return a[1][0] == b[1][0]


def _given_ok(a, b):
    """First given name must agree; later ones may be initials or omitted
    (the shorter remainder must appear, in order, in the longer one)."""
    if not a or not b or not _unit_ok(a[0], b[0]):
        return False
    short, long_ = (a[1:], b[1:]) if len(a) <= len(b) else (b[1:], a[1:])
    i = 0
    for u in long_:
        if i < len(short) and _unit_ok(short[i], u):
            i += 1
    return i == len(short)


def _family_ok(a, b):
    if a == b:
        return True
    if ALLOW_DROPPED_SECOND_SURNAME:
        short, long_ = (a, b) if len(a) < len(b) else (b, a)
        return len(short) >= 1 and long_[:len(short)] == short
    return False


def splits_match(sa, sb):
    return any(_family_ok(fa, fb) and _given_ok(ga, gb)
               for ga, fa in sa for gb, fb in sb)


def names_match(a, b):
    return splits_match(name_splits(a), name_splits(b))


# ----------------------------------------------------------------------------
# Database
# ----------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS orcid_holders (
    orcid TEXT NOT NULL, qid TEXT NOT NULL, multi INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (orcid, qid));
CREATE INDEX IF NOT EXISTS ix_holders_qid ON orcid_holders(qid);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS orcid_progress (
    orcid TEXT PRIMARY KEY, checked_at TEXT NOT NULL, works INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS candidates (
    id INTEGER PRIMARY KEY,
    orcid TEXT NOT NULL, author_qid TEXT NOT NULL, doi TEXT NOT NULL,
    position INTEGER NOT NULL, cr_given TEXT, cr_family TEXT,
    authenticated INTEGER, orcid_repeats INTEGER NOT NULL DEFAULT 1,
    harvested_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    paper_qid TEXT, outcome TEXT, reason TEXT, decided_at TEXT, batch_file TEXT,
    UNIQUE (author_qid, doi));
CREATE INDEX IF NOT EXISTS ix_cand_status ON candidates(status, doi);
CREATE TABLE IF NOT EXISTS exports (
    id INTEGER PRIMARY KEY,
    candidate_id INTEGER NOT NULL, paper_qid TEXT NOT NULL,
    batch_file TEXT NOT NULL, written_at TEXT NOT NULL, style TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_exports_cand ON exports(candidate_id);
CREATE INDEX IF NOT EXISTS ix_exports_file ON exports(batch_file);
CREATE TABLE IF NOT EXISTS doi_map (
    doi TEXT PRIMARY KEY, paper_qid TEXT, n_matches INTEGER NOT NULL,
    all_qids TEXT, looked_up_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS paper_log (
    id INTEGER PRIMARY KEY,
    paper_qid TEXT NOT NULL, revid INTEGER, checked_at TEXT NOT NULL,
    n_author_strings INTEGER, n_candidates INTEGER, n_changed INTEGER,
    changed_qids TEXT, batch_file TEXT);
CREATE INDEX IF NOT EXISTS ix_paperlog ON paper_log(paper_qid, checked_at);
CREATE TABLE IF NOT EXISTS dump_files (
    dump TEXT NOT NULL, file TEXT NOT NULL, scanned_at TEXT NOT NULL,
    works INTEGER, candidates INTEGER, newest TEXT,
    PRIMARY KEY (dump, file));
"""


def open_db():
    db = sqlite3.connect(os.path.join(ensure_dir(os.path.dirname(db_path())),
                                      os.path.basename(db_path())))
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    migrate_db(db)
    return db


DB_VERSION = 2


def migrate_db(db):
    """Bring an older database up to DB_VERSION. Version 1 wrote commands while
    processing (outcome 'linked', file in candidates.batch_file); version 2
    keeps verifying and writing apart:
      candidates.outcome    'verified' (passed the checks; was 'linked'),
                            'applied' (written to a file, later found live on
                            Wikidata), 'already_linked', 'skipped'
      candidates.matched_string   the P2093 string a verified match replaces
      candidates.written_at / times_written / batch_file   the latest file
      exports               one row per match per file written
      paper_log.step        'process' (v1), 'verify', 'generate' or 'recheck'
    """
    row = db.execute("SELECT value FROM meta WHERE key='db_version'").fetchone()
    version = int(row[0]) if row else 1
    if version >= DB_VERSION:
        return
    cols = {r[1] for r in db.execute("PRAGMA table_info(candidates)")}
    plcols = {r[1] for r in db.execute("PRAGMA table_info(paper_log)")}
    with db:
        if "matched_string" not in cols:
            db.execute("ALTER TABLE candidates ADD COLUMN matched_string TEXT")
        if "written_at" not in cols:
            db.execute("ALTER TABLE candidates ADD COLUMN written_at TEXT")
        if "times_written" not in cols:
            db.execute("ALTER TABLE candidates ADD COLUMN times_written INTEGER NOT NULL DEFAULT 0")
        if "step" not in plcols:
            db.execute("ALTER TABLE paper_log ADD COLUMN step TEXT")
        db.execute("UPDATE paper_log SET step='process' WHERE step IS NULL")
        # v1 'linked' rows: commands were written in the same step
        db.execute("""INSERT INTO exports (candidate_id, paper_qid, batch_file, written_at, style)
                      SELECT id, paper_qid, batch_file, decided_at, 'switch' FROM candidates
                      WHERE outcome='linked' AND batch_file IS NOT NULL""")
        db.execute("""UPDATE candidates SET outcome='verified', matched_string=reason, reason='',
                      written_at=CASE WHEN batch_file IS NOT NULL THEN decided_at END,
                      times_written=CASE WHEN batch_file IS NOT NULL THEN 1 ELSE 0 END
                      WHERE outcome='linked'""")
        db.execute("CREATE INDEX IF NOT EXISTS ix_cand_outcome ON candidates(outcome, paper_qid)")
        db.execute("INSERT OR REPLACE INTO meta VALUES ('db_version', ?)", (str(DB_VERSION),))


# ----------------------------------------------------------------------------
# Reports: OpenDocument spreadsheets (.ods), written without extra libraries
# ----------------------------------------------------------------------------

ODS_MAX_ROWS = 1_000_000     # rows per sheet (LibreOffice and Excel stop near 1,048,576)
_ODS_NS = ('xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
           'xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0" '
           'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
           'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
           'xmlns:fo="urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0" '
           'xmlns:config="urn:oasis:names:tc:opendocument:xmlns:config:1.0" '
           'office:version="1.2"')
_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")


def _xml(text):
    return (_XML_BAD.sub("", str(text)).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _ods_cell(v):
    if v is None or v == "":
        return "<table:table-cell/>"
    if isinstance(v, bool):
        v = int(v)
    if isinstance(v, (int, float)):
        return f'<table:table-cell office:value-type="float" office:value="{v}"><text:p>{v}</text:p></table:table-cell>'
    return f'<table:table-cell office:value-type="string"><text:p>{_xml(v)}</text:p></table:table-cell>'


def write_ods(path, header, rows, sheet="Sheet1", progress=None):
    """Write header + rows as an .ods spreadsheet with a bold, frozen header
    row. Numbers stay numbers; everything else is text (so ORCIDs, DOIs and
    dates are never reformatted). Rows beyond ODS_MAX_ROWS go to more sheets."""
    head = ('<table:table-row table:style-name="ro1">'
            + "".join(f'<table:table-cell table:style-name="hdr" office:value-type="string">'
                      f'<text:p>{_xml(h)}</text:p></table:table-cell>' for h in header)
            + "</table:table-row>")
    names = []
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/vnd.oasis.opendocument.spreadsheet",
                   compress_type=zipfile.ZIP_STORED)
        with z.open("content.xml", "w") as raw:
            f = io.TextIOWrapper(raw, encoding="utf-8", newline="")
            f.write(f'<?xml version="1.0" encoding="UTF-8"?>\n<office:document-content {_ODS_NS}>'
                    '<office:automatic-styles>'
                    '<style:style style:name="hdr" style:family="table-cell">'
                    '<style:text-properties fo:font-weight="bold"/></style:style>'
                    '<style:style style:name="ro1" style:family="table-row"/>'
                    '</office:automatic-styles><office:body><office:spreadsheet>')
            n_in_sheet, open_sheet = 0, False
            for row in rows:
                if not open_sheet or n_in_sheet >= ODS_MAX_ROWS:
                    if open_sheet:
                        f.write("</table:table>")
                    names.append(sheet if not names else f"{sheet} ({len(names) + 1})")
                    f.write(f'<table:table table:name="{_xml(names[-1])}">'
                            f'<table:table-column table:number-columns-repeated="{max(len(header), 1)}"/>'
                            + head)
                    open_sheet, n_in_sheet = True, 0
                f.write("<table:table-row>" + "".join(_ods_cell(v) for v in row)
                        + "</table:table-row>")
                n_in_sheet += 1
                if progress is not None:
                    progress.update(1)
            if not open_sheet:
                names.append(sheet)
                f.write(f'<table:table table:name="{_xml(sheet)}">'
                        f'<table:table-column table:number-columns-repeated="{max(len(header), 1)}"/>'
                        + head)
            f.write("</table:table></office:spreadsheet></office:body></office:document-content>")
            f.flush()
            f.detach()
        frozen = "".join(
            f'<config:config-item-map-entry config:name="{_xml(n)}">'
            '<config:config-item config:name="VerticalSplitMode" config:type="short">2</config:config-item>'
            '<config:config-item config:name="VerticalSplitPosition" config:type="int">1</config:config-item>'
            '<config:config-item config:name="ActiveSplitRange" config:type="short">2</config:config-item>'
            '<config:config-item config:name="PositionBottom" config:type="int">1</config:config-item>'
            '</config:config-item-map-entry>' for n in names)
        z.writestr("settings.xml",
                   f'<?xml version="1.0" encoding="UTF-8"?>\n<office:document-settings {_ODS_NS}>'
                   '<office:settings><config:config-item-set config:name="ooo:view-settings">'
                   '<config:config-item-map-indexed config:name="Views"><config:config-item-map-entry>'
                   '<config:config-item-map-named config:name="Tables">' + frozen +
                   '</config:config-item-map-named></config:config-item-map-entry>'
                   '</config:config-item-map-indexed></config:config-item-set></office:settings>'
                   '</office:document-settings>')
        z.writestr("META-INF/manifest.xml",
                   '<?xml version="1.0" encoding="UTF-8"?>\n<manifest:manifest '
                   'xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0" '
                   'manifest:version="1.2">'
                   '<manifest:file-entry manifest:full-path="/" manifest:version="1.2" '
                   'manifest:media-type="application/vnd.oasis.opendocument.spreadsheet"/>'
                   '<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>'
                   '<manifest:file-entry manifest:full-path="settings.xml" manifest:media-type="text/xml"/>'
                   '</manifest:manifest>')


def write_report(name, header, rows, progress=None):
    """Replace output/reports/<name>.ods. If that file is open in a spreadsheet
    program (Windows locks it), write <name>_<time>.ods instead and say so."""
    folder = ensure_dir(reports_dir())
    path = os.path.join(folder, name + ".ods")
    tmp = path + ".part"
    write_ods(tmp, header, rows, sheet=name, progress=progress)
    try:
        os.replace(tmp, path)
    except PermissionError:
        alt = os.path.join(folder, f"{name}_{utcnow():%Y%m%d_%H%M%S}.ods")
        os.replace(tmp, alt)
        sys.stderr.write(f"{name}.ods is open in another program; wrote {alt} instead.\n")
        return alt
    return path


def report_duplicate_dois(db):
    """DOIs found on two or more Wikidata items (such papers are skipped)."""
    return write_report("duplicate_dois", ["doi", "items", "looked_up_at"], db.execute(
        "SELECT doi, all_qids, looked_up_at FROM doi_map WHERE n_matches > 1 ORDER BY doi"))


def report_crossref_too_large(db):
    """ORCIDs whose works Crossref couldn't return; retried after RECHECK_DAYS."""
    return write_report("crossref_too_large", ["checked_at", "orcid", "item"], db.execute(
        """SELECT p.checked_at, p.orcid, GROUP_CONCAT(h.qid, ' ') FROM orcid_progress p
           LEFT JOIN orcid_holders h ON h.orcid = p.orcid WHERE p.works = -1
           GROUP BY p.orcid ORDER BY p.checked_at, p.orcid"""))


# ----------------------------------------------------------------------------
# Step 0: ORCID holders from QLever
# ----------------------------------------------------------------------------

def sparql_service():
    """(log key, seconds between requests) of the query service in use."""
    return ("qlever", QLEVER_DELAY) if USE_QLEVER_DEV else ("wdqs", WDQS_DELAY)


def sparql_graphs(*order):
    """The graphs to ask, in order. qlever.dev holds all of Wikidata in one
    graph, so it is asked once (graph None)."""
    return [None] if USE_QLEVER_DEV else list(order)


def sparql_too_big(query):
    """True if the query is larger than Wikimedia's service accepts."""
    if USE_QLEVER_DEV:
        return False
    return len(requests.models.RequestEncodingMixin._encode_params({"query": query})) > WDQS_MAX_BODY


def qlever_csv(http, query, stream_to=None, graph="main", append=False):
    """Rows of a SPARQL query as CSV, from Wikimedia's QLever service (graph
    "main" or "scholarly") or from qlever.dev (USE_QLEVER_DEV; graph ignored).
    With stream_to, the answer is saved to that file instead (appended with
    append=True)."""
    key, delay = sparql_service()
    url = QLEVER_API if USE_QLEVER_DEV else WDQS_API[graph or "main"]
    r = http.request(key, delay, "POST", url,
                     data={"query": query}, headers={"Accept": "text/csv"},
                     stream=stream_to is not None,
                     timeout=None if stream_to else HTTP_TIMEOUT)
    if stream_to is None:
        return list(csv.reader(io.StringIO(r.content.decode("utf-8"))))
    where = "" if USE_QLEVER_DEV else f" ({graph or 'main'} graph)"
    Http.say(f"[{key}] query answered{where}; downloading the results...")
    started = time.time()
    with open(stream_to, "ab" if append else "wb") as f:
        prog = Progress(desc="Downloading", unit="MB")
        got = 0
        for block in r.iter_content(1 << 20):
            check_stop()
            f.write(block)
            got += len(block)
            prog.update(1)
        prog.close()
    Http.say(f"[{key}] download complete: {_size(got)} in {time.time() - started:.0f}s")
    return None


def cmd_refresh_orcids(args):
    http, db = Http(), open_db()
    tmp = os.path.join(ensure_dir(DATA_DIR), "orcid_holders_download.csv")
    log("Asking the query service for every item with an ORCID (one large query)...")
    qlever_csv(http, "PREFIX wdt: <http://www.wikidata.org/prop/direct/>\n"
                     "SELECT ?a ?orcid WHERE { ?a wdt:P496 ?orcid }", stream_to=tmp)
    # Each phase below shows its own progress, so the window never sits on the
    # finished download with nothing moving. Work is done in slices so the
    # Stop button is honoured and the window stays responsive.
    started = time.time()
    rows = []
    size_mb = max(os.path.getsize(tmp) / 1e6, 0.1)
    prog = Progress(total=round(size_mb), desc="Reading the downloaded list", unit="MB")
    done_mb = 0
    with open(tmp, encoding="utf-8", newline="") as f:
        reader = csv.reader(f)
        next(reader, None)
        read_bytes = 0
        for i, rec in enumerate(reader):
            if len(rec) != 2:
                continue
            iri, orcid = rec
            read_bytes += len(iri) + len(orcid) + 2
            q, o = qid_from_iri(iri), norm_orcid(orcid)
            if q and o:
                rows.append((o, q))
            if i % 50000 == 0:
                check_stop()
                mb = min(int(read_bytes / 1e6), round(size_mb))
                if mb > done_mb:
                    prog.update(mb - done_mb)
                    done_mb = mb
    prog.update(max(round(size_mb) - done_mb, 0))
    prog.close()
    log(f"Read {len(rows):,} ORCID statements ({time.time() - started:.0f}s).")
    if len(rows) < 100000:
        raise UserError(f"Only {len(rows)} rows came back; refusing to replace the "
                        f"existing list. Check {tmp}.")

    # replace the list in one transaction: if anything stops it, the old list stays
    step = 50000
    prog = Progress(total=len(rows), desc="Saving the list to the database", unit="rows")
    if db.in_transaction:
        db.commit()
    db.execute("BEGIN")
    try:
        db.execute("DELETE FROM orcid_holders")
        for i in range(0, len(rows), step):
            check_stop()
            db.executemany("INSERT OR IGNORE INTO orcid_holders(orcid, qid) VALUES (?,?)",
                           rows[i:i + step])
            prog.update(len(rows[i:i + step]))
        prog.close()
        prog = Progress(desc="Finding ORCIDs that are on two or more items", unit="steps")
        db.execute("""UPDATE orcid_holders SET multi = 1 WHERE orcid IN (
                        SELECT orcid FROM orcid_holders GROUP BY orcid
                        HAVING COUNT(DISTINCT qid) > 1)""")
        db.execute("INSERT OR REPLACE INTO meta VALUES ('orcids_refreshed', ?)", (iso(utcnow()),))
        prog.close()
        log("Saving (committing to the database)...")
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    n_rows = len(rows)
    del rows
    prog = Progress(desc="Writing the duplicate ORCID report", unit="rows")
    path = write_report("duplicate_orcids", ["orcid", "items"], db.execute(
        """SELECT orcid, GROUP_CONCAT(qid, ' ') FROM orcid_holders
           WHERE multi = 1 GROUP BY orcid ORDER BY orcid"""), progress=prog)
    prog.close()
    n_dupes = prog.n
    os.remove(tmp)
    total = db.execute("SELECT COUNT(DISTINCT qid) FROM orcid_holders").fetchone()[0]
    log(f"Loaded {n_rows:,} ORCID statements on {total:,} items in "
        f"{time.time() - started:.0f}s. {n_dupes:,} ORCIDs are on 2+ items "
        f"(written to {path}; never used).")


# ----------------------------------------------------------------------------
# Step 1: find candidates (harvest) from Crossref
# ----------------------------------------------------------------------------

MIN_CROSSREF_ROWS = 10


def crossref_works_for_orcids(http, orcids, rows=None):
    """Yield Crossref work records (DOI + author list) for any of the ORCIDs.
    Pages start at `rows` works. When Crossref says a page is too large (papers
    with thousands of authors), the same page is asked for again in a size that
    should fit, and the rest continues at that size. Raises ResponseTooLarge
    only when even MIN_CROSSREF_ROWS works are too much."""
    rows = rows or CROSSREF_ROWS
    params = {
        "filter": ",".join(f"orcid:{o}" for o in orcids),
        "select": "DOI,author",
        "rows": rows,
        "cursor": "*",
        "mailto": CONTACT_EMAIL,
    }
    headers = {}
    if CROSSREF_PLUS_TOKEN:
        headers["Crossref-Plus-API-Token"] = f"Bearer {CROSSREF_PLUS_TOKEN}"
    while True:
        params["rows"] = rows
        try:
            r = http.request("crossref", CROSSREF_DELAY, "GET", CROSSREF_API,
                             params=params, headers=headers)
        except ResponseTooLarge as e:
            if rows <= MIN_CROSSREF_ROWS:
                raise
            smaller = e.smaller_rows(rows)
            size = f" ({e.size / 1e6:.0f} MB)" if e.size else ""
            Http.say(f"[crossref] a page of {rows} works was too large for Crossref{size}; "
                     f"continuing with {smaller} per page")
            rows = smaller
            continue
        msg = r.json()["message"]
        items = msg.get("items", [])
        yield from items
        if len(items) < rows or not msg.get("next-cursor"):
            return
        params["cursor"] = msg["next-cursor"]


def candidates_from_work(work, wanted):
    """wanted: {orcid: qid}. Returns candidate tuples for one Crossref work."""
    doi = (work.get("DOI") or "").strip().upper()
    authors = work.get("author") or []
    if not doi or not authors:
        return []
    counts = {}
    for a in authors:
        o = norm_orcid(a.get("ORCID"))
        if o:
            counts[o] = counts.get(o, 0) + 1
    out = []
    for idx, a in enumerate(authors, start=1):
        o = norm_orcid(a.get("ORCID"))
        if o in wanted:
            out.append(dict(orcid=o, author_qid=wanted[o], doi=doi, position=idx,
                            cr_given=(a.get("given") or "").strip(),
                            cr_family=(a.get("family") or "").strip(),
                            authenticated=1 if a.get("authenticated-orcid") else 0,
                            orcid_repeats=counts[o]))
    return out


UPSERT_CANDIDATE = """
INSERT INTO candidates (orcid, author_qid, doi, position, cr_given, cr_family,
                        authenticated, orcid_repeats, harvested_at)
VALUES (:orcid, :author_qid, :doi, :position, :cr_given, :cr_family,
        :authenticated, :orcid_repeats, :now)
ON CONFLICT (author_qid, doi) DO UPDATE SET
    orcid = excluded.orcid, position = excluded.position,
    cr_given = excluded.cr_given, cr_family = excluded.cr_family,
    authenticated = excluded.authenticated,
    orcid_repeats = excluded.orcid_repeats, harvested_at = excluded.harvested_at,
    status = CASE WHEN candidates.status = 'done'
                   AND candidates.outcome NOT IN ('verified', 'applied', 'already_linked')
                   AND candidates.decided_at < :cutoff
                  THEN 'pending' ELSE candidates.status END
"""


# ORCIDs that can be used: on exactly one item, and that item has no other
# ORCID that is shared with another item
_USABLE_ORCIDS = """FROM orcid_holders h
        WHERE h.multi = 0
          AND h.qid NOT IN (SELECT qid FROM orcid_holders WHERE multi = 1)"""
_NOT_RECENTLY_SEARCHED = """AND NOT EXISTS (SELECT 1 FROM orcid_progress p
                          WHERE p.orcid = h.orcid AND p.checked_at > ?)"""


def harvest_pool(db):
    """(usable ORCIDs, how many of them need searching: never searched, or
    last searched more than RECHECK_DAYS ago)."""
    total = db.execute(f"SELECT COUNT(*) {_USABLE_ORCIDS}").fetchone()[0]
    left = db.execute(f"SELECT COUNT(*) {_USABLE_ORCIDS} {_NOT_RECENTLY_SEARCHED}",
                      (cutoff_iso(),)).fetchone()[0]
    return total, left


def cmd_harvest(args, http=None, db=None):
    http, db = http or Http(), db or open_db()
    if not db.execute("SELECT 1 FROM orcid_holders LIMIT 1").fetchone():
        raise UserError("No ORCID list yet. Run 'refresh-orcids' (Refresh ORCID list) first.")
    on_batch = getattr(args, "on_batch", None)   # long run: overall progress
    cutoff = cutoff_iso()
    todo = db.execute(f"""
        SELECT h.orcid, h.qid {_USABLE_ORCIDS} {_NOT_RECENTLY_SEARCHED}
        ORDER BY h.orcid LIMIT ?""", (cutoff, args.orcids)).fetchall()
    if not todo:
        log("Every ORCID has been checked within the last "
            f"{RECHECK_DAYS} days. Nothing to harvest.")
        return 0
    if on_batch is None:     # on its own: show the overall bar for this run
        on_batch = _OverallProgress.orcids(db, time.time()).add
    prog = Progress(total=len(todo), desc="Crossref", unit="ORCIDs")
    done = n_cand = 0
    try:
        for batch in chunks(todo, CROSSREF_ORCIDS_PER_REQUEST):
            check_stop()
            n_cand += _harvest_batch(http, db, batch, cutoff)
            done += len(batch)
            prog.update(len(batch))
            if on_batch is not None:
                on_batch(len(batch))
            prog.set_postfix(f"{n_cand} candidates")
    finally:
        prog.close()
        log(f"Harvested {n_cand} author-work candidates from {done} ORCIDs.")
    return done


def _harvest_batch(http, db, batch, cutoff):
    """Fetch and store candidates for one batch of ORCIDs; returns how many.
    Nothing is saved for the batch unless it completes."""
    wanted = {o: q for o, q in batch}
    found, works, too_large = _fetch_candidates(http, wanted, CROSSREF_ROWS)
    now = iso(utcnow())
    with db:
        for c in found:
            db.execute(UPSERT_CANDIDATE, dict(c, now=now, cutoff=cutoff))
        # works = -1 marks an ORCID Crossref couldn't serve; retried after RECHECK_DAYS
        db.executemany("INSERT OR REPLACE INTO orcid_progress VALUES (?,?,?)",
                       [(o, now, -1 if o in too_large else works.get(o, 0)) for o in wanted])
    if too_large:
        report_crossref_too_large(db)
        log(f"Crossref couldn't return the works of {len(too_large)} ORCID(s) even "
            f"{MIN_CROSSREF_ROWS} at a time (huge author lists); listed in reports/"
            "crossref_too_large.ods and skipped for now.")
    return len(found)


def _fetch_candidates(http, wanted, rows):
    """Collect candidates for {orcid: qid}. Page sizes shrink by themselves
    (crossref_works_for_orcids); if even the minimum page is too large, split
    the ORCIDs into halves to isolate the one with huge author lists.
    Returns (candidates, {orcid: n_works}, [orcids Crossref couldn't serve])."""
    try:
        found, works = [], {}
        for work in crossref_works_for_orcids(http, list(wanted), rows):
            for c in candidates_from_work(work, wanted):
                works[c["orcid"]] = works.get(c["orcid"], 0) + 1
                found.append(c)
        return found, works, []
    except ResponseTooLarge:
        # even MIN_CROSSREF_ROWS works were too much: find the ORCID(s) responsible
        if len(wanted) == 1:
            return [], {}, list(wanted)
        items = list(wanted.items())
        half = len(items) // 2
        f1, w1, t1 = _fetch_candidates(http, dict(items[:half]), CROSSREF_ROWS)
        f2, w2, t2 = _fetch_candidates(http, dict(items[half:]), CROSSREF_ROWS)
        return f1 + f2, {**w1, **w2}, t1 + t2


# ----------------------------------------------------------------------------
# Step 1 from a Crossref public data file (yearly snapshot of every work)
# ----------------------------------------------------------------------------
# Crossref publishes all its metadata once a year as a folder of ~36,000
# .jsonl.gz files (older years: .json.gz files holding {"items": [...]}).
# Reading it finds the works of every ORCID at once, without the API. Files
# are read by several processes; each file's candidates are saved as soon as it
# is done, so a scan that is stopped carries on where it left off.

def dump_files_in(path):
    """The data files of a dump folder (or a single file), in a stable order."""
    if os.path.isfile(path):
        return [path]
    if not os.path.isdir(path):
        raise UserError(f"Not found: {path}")
    names = [n for n in os.listdir(path) if n.endswith((".jsonl.gz", ".json.gz"))]
    if not names:
        raise UserError(f"No Crossref data files (.jsonl.gz or .json.gz) in {path}")

    def key(n):
        stem = n.split(".", 1)[0]
        return (0, int(stem), n) if stem.isdigit() else (1, 0, n)
    return [os.path.join(path, n) for n in sorted(names, key=key)]


def _dump_work(work, out):
    authors = work.get("author") or []
    doi = (work.get("DOI") or "").strip().upper()
    if not doi or not authors:
        return
    found = []
    for idx, a in enumerate(authors, start=1):
        o = a.get("ORCID")
        if o:
            o = norm_orcid(o)
            if o:
                found.append((idx, o, (a.get("given") or "").strip(),
                              (a.get("family") or "").strip(),
                              1 if a.get("authenticated-orcid") else 0))
    if found:
        out.append((doi, found))


def _scan_dump_file(path):
    """Runs in a worker process. Returns (path, works read, [(DOI, [(position,
    ORCID, given, family, authenticated)])] for works with any ORCID, newest
    'indexed' date seen, error message or None)."""
    out, n, newest = [], 0, ""
    try:
        with open(path, "rb") as f:
            data = gzip.decompress(f.read())
        if path.endswith(".jsonl.gz"):
            for line in data.split(b"\n"):
                if not line:
                    continue
                n += 1
                if b'"ORCID"' not in line:      # most works: skip without parsing
                    continue
                work = json.loads(line)
                _dump_work(work, out)
                newest = max(newest, ((work.get("indexed") or {}).get("date-time") or ""))
        else:
            for work in json.loads(data).get("items", []):
                n += 1
                _dump_work(work, out)
                newest = max(newest, ((work.get("indexed") or {}).get("date-time") or ""))
        return path, n, out, newest, None
    except Exception as e:  # damaged or incomplete file
        return path, n, [], "", f"{type(e).__name__}: {e}"


def _dump_workers():
    if DUMP_WORKERS and DUMP_WORKERS > 0:
        return int(DUMP_WORKERS)
    return max(1, min((os.cpu_count() or 2) - 1, 8))


def cmd_scan_dump(args, db=None):
    """Step 1 from a Crossref public data file: candidates for every usable
    ORCID. When every file has been read, those ORCIDs count as searched now,
    so the API search (cmd_harvest) skips them for RECHECK_DAYS."""
    db = db or open_db()
    if not db.execute("SELECT 1 FROM orcid_holders LIMIT 1").fetchone():
        raise UserError("No ORCID list yet. Run 'refresh-orcids' (Refresh ORCID list) first.")
    folder = os.path.abspath(args.path)
    files = dump_files_in(folder)
    dump = os.path.normcase(folder)
    started = time.time()

    # a scan started with a different ORCID list starts over
    listed = (db.execute("SELECT value FROM meta WHERE key='orcids_refreshed'").fetchone()
              or [""])[0]
    key = "dump_scan:" + dump
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    if row and row[0] != listed:
        with db:
            db.execute("DELETE FROM dump_files WHERE dump=?", (dump,))
        log("The ORCID list was downloaded again since this data file was last read, "
            "so it is read again from the start.")
    with db:
        db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, listed))
    done = {r[0] for r in db.execute("SELECT file FROM dump_files WHERE dump=?", (dump,))}
    todo = [f for f in files if os.path.basename(f) not in done]
    log(f"Crossref data file: {folder}")
    log(f"{len(files):,} files; {len(done):,} already read"
        + (", carrying on with the rest." if done and todo else "."))

    # bar 1: this run's files; bar 2 (the window's overall bar): every file
    prog = Progress(total=len(todo), desc="Data file (this run)", unit="files")
    prog.set_postfix("loading the ORCID list...")
    overall = _OverallProgress(len(files), len(todo), started, what="files",
                               needed="still needed reading", did="read",
                               empty="none found",
                               none_left=f"every one of the {len(files):,} has been read")
    wanted = dict(db.execute(f"SELECT h.orcid, h.qid {_USABLE_ORCIDS}").fetchall())
    log(f"Looking for the works of {len(wanted):,} usable ORCIDs.")
    cutoff = cutoff_iso()
    n_cand = n_works = 0
    errors = []
    if todo:
        workers = min(_dump_workers(), len(todo))
        log(f"Reading with {workers} process{'es' if workers > 1 else ''}...")
        ctx = multiprocessing.get_context("spawn")
        pool = ctx.Pool(workers)
        try:
            for path, n, found, newest, err in pool.imap_unordered(_scan_dump_file, todo):
                check_stop()
                if err:
                    errors.append((os.path.basename(path), err))
                    log(f"Could not read {os.path.basename(path)} ({err}); skipped.")
                    prog.update(1)
                    overall.add(1)
                    continue
                now = iso(utcnow())
                cands = []
                for doi, authors in found:
                    counts = {}
                    for a in authors:
                        counts[a[1]] = counts.get(a[1], 0) + 1
                    for pos, o, given, family, auth in authors:
                        qid = wanted.get(o)
                        if qid:
                            cands.append(dict(orcid=o, author_qid=qid, doi=doi, position=pos,
                                              cr_given=given, cr_family=family,
                                              authenticated=auth, orcid_repeats=counts[o],
                                              now=now, cutoff=cutoff))
                with db:
                    db.executemany(UPSERT_CANDIDATE, cands)
                    db.execute("INSERT OR REPLACE INTO dump_files VALUES (?,?,?,?,?,?)",
                               (dump, os.path.basename(path), now, n, len(cands), newest))
                n_cand += len(cands)
                n_works += n
                prog.update(1)
                overall.add(1)
                el = time.time() - started
                left = len(todo) - prog.n
                eta = f"; about {_duration(left * el / max(prog.n, 1))} left"
                prog.set_postfix(f"{n_cand:,} candidates{eta}")
        except BaseException:
            pool.terminate()
            raise
        else:
            pool.close()
        finally:
            pool.join()
            prog.close()
            log(f"Read {n_works:,} works this time and found {n_cand:,} author-work candidates "
                f"in {_duration(time.time() - started)}.")
    else:
        prog.close()

    if errors:
        log(f"{len(errors)} file(s) could not be read; run this again to retry them "
            "(download them again if it keeps failing).")
        return n_cand
    total_works, newest = db.execute(
        "SELECT SUM(works), MAX(newest) FROM dump_files WHERE dump=?", (dump,)).fetchone()
    # every file is read: the usable ORCIDs count as searched now
    log("Every file is read. Marking the ORCIDs as searched...")
    now = iso(utcnow())
    with db:
        db.execute("""INSERT OR REPLACE INTO orcid_progress (orcid, checked_at, works)
                      SELECT h.orcid, ?, COALESCE(c.n, 0)
                      FROM orcid_holders h
                      LEFT JOIN (SELECT orcid, COUNT(*) AS n FROM candidates
                                 GROUP BY orcid) c ON c.orcid = h.orcid
                      WHERE h.multi = 0
                        AND h.qid NOT IN (SELECT qid FROM orcid_holders WHERE multi = 1)""",
                   (now,))
        db.execute("INSERT OR REPLACE INTO meta VALUES ('dump_last_scan', ?)",
                   (f"{folder} (works up to {(newest or '?')[:10]}), finished {now}",))
    log(f"Done: {total_works or 0:,} works in {len(files):,} files, newest from "
        f"{(newest or '?')[:10]}. All {len(wanted):,} usable ORCIDs count as searched now; "
        f"'Find candidates' with the Crossref API searches them again after {RECHECK_DAYS} "
        "days, which also picks up works added since the data file was made.")
    return n_cand


# ----------------------------------------------------------------------------
# Step 2 helpers: QLever DOI lookup, Wikidata, OpenAlex
# ----------------------------------------------------------------------------

def sparql_str(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def resolve_dois(http, db, dois):
    """Fill doi_map for the given (uppercase) DOIs."""
    now = iso(utcnow())
    for batch in chunks(dois, QLEVER_DOIS_PER_QUERY):
        check_stop()
        rows = []
        # most DOIs are on scholarly articles; books, datasets etc. are in "main"
        for graph in sparql_graphs("scholarly", "main"):
            rows += _qlever_split(http, batch, lambda g: (
                "PREFIX wdt: <http://www.wikidata.org/prop/direct/>\n"
                "SELECT ?doi ?paper WHERE { VALUES ?doi { "
                + " ".join(sparql_str(d) for d in g)
                + " } ?paper wdt:P356 ?doi . }"), graph)
        hits = {}
        for rec in rows:
            if len(rec) != 2:
                continue
            doi, iri = rec
            qid = qid_from_iri(iri)
            if qid:
                hits.setdefault(doi, set()).add(qid)
        recs = []
        for d in batch:
            qs = sorted(hits.get(d, ()), key=lambda x: int(x[1:]))
            recs.append((d, qs[0] if len(qs) == 1 else None, len(qs), " ".join(qs), now))
        with db:
            db.executemany("INSERT OR REPLACE INTO doi_map VALUES (?,?,?,?,?)", recs)
        if any(r[2] > 1 for r in recs):
            report_duplicate_dois(db)


def wd_get_entities(http, ids, props):
    """Returns {requested_id: entity | 'missing' | ('redirect', target)}."""
    out = {}
    for batch in chunks(ids, WIKIDATA_IDS_PER_REQUEST):
        params = {"action": "wbgetentities", "ids": "|".join(batch),
                  "props": props, "format": "json", "formatversion": 2,
                  "maxlag": WIKIDATA_MAXLAG}
        for _ in range(10):
            r = http.request("wikidata", WIKIDATA_DELAY, "GET", WIKIDATA_API, params=params)
            data = r.json()
            if data.get("error", {}).get("code") == "maxlag":
                wait = int(r.headers.get("Retry-After", "5") or 5)
                sys.stderr.write(f"\n[wikidata] maxlag; waiting {wait}s\n")
                pause(wait)
                continue
            break
        if "error" in data:
            raise ServiceError(f"wikidata: {data['error']}")
        ents = data.get("entities", {})
        for req in batch:
            e = ents.get(req)
            if e is None:  # resolved redirect may be keyed by target
                for k, v in ents.items():
                    if (v.get("redirects") or {}).get("from") == req:
                        e = v
                        break
            if e is None or "missing" in e:
                out[req] = "missing"
            elif e.get("id") != req or "redirects" in e:
                out[req] = ("redirect", e.get("id"))
            else:
                out[req] = e
    return out


def openalex_authorships(http, dois):
    """{UPPER_DOI: [orcid_or_None by position] | 'missing'}; raises on failure."""
    out = {d: "missing" for d in dois}
    for batch in chunks(dois, OPENALEX_DOIS_PER_REQUEST):
        # '|' separates values in OpenAlex filters, so skip DOIs containing it
        usable = [d for d in batch if "|" not in d and "," not in d]
        if not usable:
            continue
        params = {"filter": "doi:" + "|".join(d.lower() for d in usable),
                  "select": "doi,authorships,is_authors_truncated",
                  "per_page": OPENALEX_DOIS_PER_REQUEST, "mailto": CONTACT_EMAIL}
        if OPENALEX_API_KEY:
            params["api_key"] = OPENALEX_API_KEY
        r = http.request("openalex", OPENALEX_DELAY, "GET", OPENALEX_API, params=params)
        for w in r.json().get("results", []):
            d = (w.get("doi") or "").replace("https://doi.org/", "").upper()
            if d in out:
                out[d] = {"truncated": bool(w.get("is_authors_truncated")),
                          "orcids": [norm_orcid((a.get("author") or {}).get("orcid"))
                                     for a in w.get("authorships") or []]}
    return out


# ----------------------------------------------------------------------------
# Step 2 in bulk: every DOI on Wikidata at once, papers and authors from QLever
# ----------------------------------------------------------------------------
# The Wikidata API gives 50 items per request; QLever (a live copy of Wikidata)
# returns the same facts for thousands of papers in one query. Step 2 only
# filters: step 3 reads each paper live from the Wikidata API before writing.

BULK_DOI_THRESHOLD = 300_000      # more DOIs than this to look up: download the whole list
QLEVER_ROWS_PER_QUERY = 200_000   # statements per paper query (~10 s; big author lists are
                                  # split, and a query that times out is split in halves)
QLEVER_AUTHORS_PER_QUERY = 10_000

_QL_PREFIX = """PREFIX wd: <http://www.wikidata.org/entity/>
PREFIX wdt: <http://www.wikidata.org/prop/direct/>
PREFIX p: <http://www.wikidata.org/prop/>
PREFIX ps: <http://www.wikidata.org/prop/statement/>
PREFIX pq: <http://www.wikidata.org/prop/qualifier/>
PREFIX wikibase: <http://wikiba.se/ontology#>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
PREFIX owl: <http://www.w3.org/2002/07/owl#>
PREFIX schema: <http://schema.org/>
"""
_RANKS = {"http://wikiba.se/ontology#NormalRank": "normal",
          "http://wikiba.se/ontology#PreferredRank": "preferred",
          "http://wikiba.se/ontology#DeprecatedRank": "deprecated"}


def doi_lookups_needed(db, cutoff, total):
    """Estimate how many waiting DOIs have no recent lookup, from samples at
    several places in the DOI order."""
    seen = need = 0
    for start in ("10.1", "10.2", "10.3", "10.4", "10.5", "10.6", "10.7", "10.9"):
        dois = [r[0] for r in db.execute(
            "SELECT DISTINCT doi FROM candidates WHERE status='pending' AND doi >= ? "
            "ORDER BY doi LIMIT 2000", (start,))]
        if not dois:
            continue
        fresh = db.execute(
            f"SELECT COUNT(*) FROM doi_map WHERE looked_up_at > ? AND doi IN "
            f"({','.join('?' * len(dois))})", [cutoff, *dois]).fetchone()[0]
        seen += len(dois)
        need += len(dois) - fresh
    return int(total * need / seen) if seen else 0


def bulk_resolve_dois(http, db):
    """Fill doi_map for every waiting DOI from one download of all DOIs on
    Wikidata (about 35 million, ~2.5 GB, a few minutes), instead of thousands
    of lookups of 5,000 DOIs each."""
    tmp = os.path.join(ensure_dir(DATA_DIR), "wikidata_dois_download.csv")
    log("Downloading every DOI on Wikidata (about 35 million; a few minutes)...")
    for i, graph in enumerate(sparql_graphs("scholarly", "main")):
        # (a second file part repeats the CSV header; it is skipped as not an item)
        qlever_csv(http, _QL_PREFIX + "SELECT ?doi ?paper WHERE { ?paper wdt:P356 ?doi }",
                   stream_to=tmp, graph=graph, append=i > 0)
    started = time.time()
    try:
        db.execute("DROP TABLE IF EXISTS temp.wd_doi")
        db.execute("CREATE TEMP TABLE wd_doi (doi TEXT NOT NULL, qid TEXT NOT NULL)")
        size_mb = max(round(os.path.getsize(tmp) / 1e6), 1)
        prog = Progress(total=size_mb, desc="Reading the DOI list", unit="MB")
        batch, n, read, shown = [], 0, 0, 0
        with open(tmp, encoding="utf-8", newline="") as f:
            reader = csv.reader(f)
            next(reader, None)
            for rec in reader:
                if len(rec) != 2:
                    continue
                read += len(rec[0]) + len(rec[1]) + 4
                q = qid_from_iri(rec[1])
                if q and rec[0].strip():
                    batch.append((rec[0].strip().upper(), q))
                if len(batch) >= 100_000:
                    check_stop()
                    db.executemany("INSERT INTO wd_doi VALUES (?,?)", batch)
                    n += len(batch)
                    batch = []
                    mb = min(int(read / 1e6), size_mb)
                    prog.update(mb - shown)
                    shown = mb
        db.executemany("INSERT INTO wd_doi VALUES (?,?)", batch)
        n += len(batch)
        prog.update(size_mb - shown)
        prog.close()
        log(f"Read {n:,} DOI statements ({time.time() - started:.0f}s). Matching them with "
            "the waiting candidates...")
        prog = Progress(desc="Matching DOIs with the candidates", unit="steps")
        db.execute("CREATE INDEX temp.ix_wd_doi ON wd_doi(doi)")
        now = iso(utcnow())
        db.execute("""INSERT OR REPLACE INTO doi_map (doi, paper_qid, n_matches, all_qids,
                                                      looked_up_at)
                      SELECT p.doi,
                             CASE WHEN COUNT(DISTINCT w.qid) = 1 THEN MIN(w.qid) END,
                             COUNT(DISTINCT w.qid), COALESCE(GROUP_CONCAT(DISTINCT w.qid), ''), ?
                      FROM (SELECT DISTINCT doi FROM candidates WHERE status='pending') p
                      LEFT JOIN wd_doi w ON w.doi = p.doi
                      GROUP BY p.doi""", (now,))
        # same format as resolve_dois: all items, space-separated, in number order
        multi = db.execute("SELECT doi, all_qids FROM doi_map WHERE n_matches > 1 AND "
                           "looked_up_at = ?", (now,)).fetchall()
        db.executemany("UPDATE doi_map SET all_qids = ? WHERE doi = ?",
                       [(" ".join(sorted(set(q.split(",")), key=lambda x: int(x[1:]))), d)
                        for d, q in multi])
        db.execute("INSERT OR REPLACE INTO meta VALUES ('dois_downloaded', ?)", (now,))
        db.commit()
        prog.close()
        found, total = db.execute("SELECT SUM(n_matches > 0), COUNT(*) FROM doi_map "
                                  "WHERE looked_up_at = ?", (now,)).fetchone()
        log(f"{found or 0:,} of the {total:,} waiting DOIs are on Wikidata "
            f"({time.time() - started:.0f}s).")
        if multi:
            report_duplicate_dois(db)
    finally:
        if db.in_transaction:
            db.rollback()
        db.execute("DROP TABLE IF EXISTS temp.wd_doi")
        try:
            os.remove(tmp)
        except OSError:
            pass


def _ql_values(qids):
    return " ".join("wd:" + q for q in qids)


def _qlever_split(http, items, make_query, graph="main"):
    """Rows of make_query(items). A query larger than the service accepts is
    sent in halves; so is one the service stopped at its time limit."""
    query = make_query(items)
    if len(items) > 1 and sparql_too_big(query):
        half = len(items) // 2
        return (_qlever_split(http, items[:half], make_query, graph)
                + _qlever_split(http, items[half:], make_query, graph))
    try:
        return qlever_csv(http, query, graph=graph)[1:]
    except (QueryTimedOut, RequestTooLarge) as e:
        if len(items) == 1:
            raise
        half = len(items) // 2
        why = "took too long" if isinstance(e, QueryTimedOut) else "was too large"
        Http.say(f"[{sparql_service()[0]}] a query for {len(items):,} items {why}; "
                 f"asking for {half:,} and {len(items) - half:,} separately")
        return (_qlever_split(http, items[:half], make_query, graph)
                + _qlever_split(http, items[half:], make_query, graph))


def _ql_statement(value, rank, item=False):
    q = qid_from_iri(value) if item else None
    if item and q:
        snak = {"snaktype": "value", "datavalue": {"value": {"id": q}}}
    elif not item and value and not value.startswith(("http://www.wikidata.org/.well-known/",
                                                      "_:")):
        snak = {"snaktype": "value", "datavalue": {"value": value}}
    else:   # "unknown value"
        snak = {"snaktype": "somevalue"}
    return {"mainsnak": snak, "rank": _RANKS.get(rank, "normal"), "qualifiers": {}}


def _in_graphs(fetch, qids, graphs):
    """fetch(qids, graph) in the first graph, then the items still missing in
    the next one (Wikimedia's service keeps scholarly articles apart)."""
    out = {q: "missing" for q in qids}
    for graph in graphs:
        todo = [q for q in qids if out[q] == "missing"]
        if not todo:
            break
        out.update({q: v for q, v in fetch(todo, graph).items() if v != "missing"})
    return out


def qlever_papers(http, qids):
    """{qid: entity | 'missing'} with the parts of each paper the checks use:
    every P2093, P50 and P356 statement (all ranks) with its series ordinals,
    and the revision ID. A paper with none of those statements counts as
    missing (papers here were found by their DOI, so they have P356)."""
    return _in_graphs(lambda todo, graph: _papers_from(http, todo, graph), qids,
                      sparql_graphs("scholarly", "main"))


def _papers_from(http, qids, graph):
    out = {q: "missing" for q in qids}
    # sizes first, so papers with thousands of authors are split over queries
    sizes = {}
    for part in chunks(qids, QLEVER_DOIS_PER_QUERY):
        check_stop()
        rows = _qlever_split(http, part, lambda g: _QL_PREFIX +
                             "SELECT ?paper (COUNT(?st) AS ?n) WHERE { VALUES ?paper { "
                             + _ql_values(g) + " } { ?paper p:P2093 ?st } UNION "
                             "{ ?paper p:P50 ?st } } GROUP BY ?paper", graph)
        for rec in rows:
            if len(rec) == 2 and qid_from_iri(rec[0]):
                sizes[qid_from_iri(rec[0])] = int(float(rec[1] or 0))
    groups, cur, cur_n = [], [], 0
    for q in qids:
        n = sizes.get(q, 0) + 3
        if cur and (cur_n + n > QLEVER_ROWS_PER_QUERY or len(cur) >= QLEVER_DOIS_PER_QUERY):
            groups.append(cur)
            cur, cur_n = [], 0
        cur.append(q)
        cur_n += n
    if cur:
        groups.append(cur)
    for group in groups:
        check_stop()
        # (this shape is fast; wrapping the UNION in OPTIONAL made QLever time out)
        rows = _qlever_split(http, group, lambda g: _QL_PREFIX + """
SELECT ?paper ?rev ?prop ?st ?value ?rank ?ord WHERE {
  VALUES ?paper { """ + _ql_values(g) + """ }
  ?paper schema:version ?rev .
  { ?paper p:P2093 ?st . ?st ps:P2093 ?value . BIND("P2093" AS ?prop) }
  UNION { ?paper p:P50 ?st . ?st ps:P50 ?value . BIND("P50" AS ?prop) }
  UNION { ?paper p:P356 ?st . ?st ps:P356 ?value . BIND("P356" AS ?prop) }
  ?st wikibase:rank ?rank .
  OPTIONAL { ?st pq:P1545 ?ord }
}""", graph)
        statements = {}
        for rec in rows:
            if len(rec) != 7:
                continue
            iri, rev, prop, st, value, rank, ordinal = rec
            q = qid_from_iri(iri)
            if q not in out:
                continue
            if out[q] == "missing":
                out[q] = {"id": q, "lastrevid": int(rev) if rev.isdigit() else None,
                          "claims": {"P2093": [], "P50": [], "P356": []}}
            if not prop or not st:
                continue
            key = (q, st)
            if key not in statements:
                statements[key] = _ql_statement(value, rank, item=(prop == "P50"))
                out[q]["claims"][prop].append(statements[key])
            if ordinal:
                quals = statements[key]["qualifiers"].setdefault("P1545", [])
                if all(x["datavalue"]["value"] != ordinal for x in quals):
                    quals.append({"snaktype": "value", "datavalue": {"value": ordinal}})
    return out


def qlever_authors(http, qids):
    """{qid: entity | 'missing' | ('redirect', target)} with what the checks
    use: human (P31 = Q5 among the best-ranked values; asking with ranks was
    ~10x slower), ORCIDs (P496, not deprecated) and the labels in every
    language (without the language: asking for it made QLever time out).
    People are in Wikimedia's "main" graph; an item not found there is looked
    for among the scholarly articles."""
    return _in_graphs(lambda todo, graph: _authors_from(http, todo, graph), qids,
                      sparql_graphs("main", "scholarly"))


def _authors_from(http, qids, graph):
    out = {q: "missing" for q in qids}
    for part in chunks(qids, QLEVER_AUTHORS_PER_QUERY):
        check_stop()
        rows = _qlever_split(http, part, lambda g: _QL_PREFIX + """
SELECT ?a ?kind ?v WHERE {
  VALUES ?a { """ + _ql_values(g) + """ }
  { ?a schema:version ?v . BIND("item" AS ?kind) }
  UNION { ?a owl:sameAs ?v . BIND("redirect" AS ?kind) }
  UNION { ?a wdt:P31 wd:Q5 . BIND("human" AS ?kind) }
  UNION { ?a p:P496 ?st . ?st ps:P496 ?v . ?st wikibase:rank ?r .
          FILTER(?r != wikibase:DeprecatedRank) BIND("orcid" AS ?kind) }
  UNION { ?a rdfs:label ?v . BIND("label" AS ?kind) }
}""", graph)
        ents, redirects = {}, {}
        for rec in rows:
            if len(rec) != 3:
                continue
            q = qid_from_iri(rec[0])
            if q not in out:
                continue
            kind, v = rec[1], rec[2]
            if kind == "redirect":
                redirects[q] = qid_from_iri(v)
                continue
            e = ents.setdefault(q, {"id": q, "claims": {"P31": [], "P496": []}, "labels": {}})
            if kind == "human":
                e["claims"]["P31"].append(_ql_statement("http://www.wikidata.org/entity/Q5",
                                                        "", item=True))
            elif kind == "orcid":
                e["claims"]["P496"].append(_ql_statement(v, ""))
            elif kind == "label":
                e["labels"][str(len(e["labels"]))] = {"value": v}   # language not needed
        for q in part:
            if q in redirects:
                out[q] = ("redirect", redirects[q])
            elif q in ents:
                out[q] = ents[q]
    return out


def openalex_for(http, dois):
    """openalex_authorships in requests of OPENALEX_DOIS_PER_REQUEST; a failed
    request marks only its own DOIs as unavailable (None)."""
    out = {}
    for part in chunks(dois, OPENALEX_DOIS_PER_REQUEST):
        check_stop()
        try:
            out.update(openalex_authorships(http, part))
        except ServiceError as e:
            sys.stderr.write(f"\n[openalex] {e}; affected papers stay pending\n")
            out.update({d: None for d in part})
    return out


# ----------------------------------------------------------------------------
# The checks (pure functions, no network); used by steps 2 and 3
# ----------------------------------------------------------------------------

def _values(entity, prop, include_deprecated=False):
    vals = []
    for st in (entity.get("claims") or {}).get(prop, []):
        if st.get("rank") == "deprecated" and not include_deprecated:
            continue
        snak = st.get("mainsnak", {})
        if snak.get("snaktype") != "value":
            continue
        v = snak["datavalue"]["value"]
        vals.append(v["id"] if isinstance(v, dict) and "id" in v else v)
    return vals


def _ordinals(statement):
    return [q["datavalue"]["value"] for q in
            (statement.get("qualifiers") or {}).get("P1545", [])
            if q.get("snaktype") == "value"]


_QS_UNSAFE = re.compile(r'["“”\t\n\r|\\]|/\*|\*/')


def qs_safe(s):
    """True if s can go between double quotes in a V1 command and come back
    unchanged (QS3 strips values, splits on | and tabs, and turns curly
    quotes into straight ones)."""
    return isinstance(s, str) and bool(s) and s == s.strip() and not _QS_UNSAFE.search(s)


def latin_labels(author):
    labels = author.get("labels") or {}
    vals = {(v["value"] if isinstance(v, dict) else v) for v in labels.values()}
    return sorted(v for v in vals if is_latin(v))


def evaluate_paper(paper_qid, doi, paper, cands, authors, openalex):
    """
    paper    : live Wikidata entity (dict)
    cands    : list of candidate dicts for this paper
    authors  : {qid: entity | 'missing' | ('redirect', ..)}
    openalex : {'truncated': bool, 'orcids': [...]} | 'missing' | None (unavailable)
               | 'skip' (don't consult OpenAlex; used when re-checking)
    Returns (decisions, matches). decisions is a list of
    (candidate_id, outcome, reason) with outcome one of verified (reason = the
    string), already_linked, skipped, deferred. matches is a list of
    (candidate, string, P2093 statement) for the verified candidates.
    """
    decisions, matches = [], []

    def decide(c, outcome, reason=""):
        decisions.append((c["id"], outcome, reason))

    if not any(str(v).upper() == doi for v in _values(paper, "P356", True)):
        for c in cands:
            decide(c, "skipped", "doi_no_longer_on_paper")
        return decisions, matches

    all_strings = [st for st in (paper.get("claims") or {}).get("P2093", [])
                   if st.get("mainsnak", {}).get("snaktype") == "value"]
    strings = [st for st in all_strings if st.get("rank") != "deprecated"]
    string_values = [st["mainsnak"]["datavalue"]["value"] for st in strings]
    # any rank: SWITCH acts on the first statement with the value, deprecated or not
    all_string_values = [st["mainsnak"]["datavalue"]["value"] for st in all_strings]
    p50 = [st for st in (paper.get("claims") or {}).get("P50", [])]
    p50_qids = set(_values(paper, "P50", True))
    p50_ordinals = {o for st in p50 for o in _ordinals(st)}
    # indexes, so papers with thousands of strings and candidates stay fast
    ords_of = [_ordinals(st) for st in strings]
    any_ordinals = any(ords_of)
    at_ordinal = {}
    for i, ords in enumerate(ords_of):
        for o in dict.fromkeys(ords):
            at_ordinal.setdefault(o, []).append(i)
    value_counts = {}
    for v in all_string_values:
        value_counts[v] = value_counts.get(v, 0) + 1
    by_family = None   # first family token -> indexes of strings (built when needed)

    def strings_like(labels):
        """Indexes i with names_match(string_values[i], l) for some label l.
        A match needs the same first family token, so only those are tried."""
        nonlocal by_family
        if by_family is None:
            by_family = {}
            for i, v in enumerate(string_values):
                for _, fam in name_splits(v):
                    by_family.setdefault(fam[0], set()).add(i)
        pool = set()
        for l in labels:
            for _, fam in name_splits(l):
                pool |= by_family.get(fam[0], set())
        return [i for i in sorted(pool)
                if any(names_match(string_values[i], l) for l in labels)]

    # Conflicts between candidates for the same paper
    by_author, by_pos = {}, {}
    for c in cands:
        by_author.setdefault(c["author_qid"], set()).add(c["position"])
        by_pos.setdefault(c["position"], set()).add(c["author_qid"])

    used_statements = {}
    passing = []
    for c in cands:
        qid, pos, orcid = c["author_qid"], c["position"], c["orcid"]
        a = authors.get(qid)

        if c["orcid_repeats"] > 1:
            decide(c, "skipped", "orcid_on_several_authors_in_crossref_record"); continue
        if REQUIRE_AUTHENTICATED_ORCID and not c["authenticated"]:
            decide(c, "skipped", "orcid_not_authenticated_in_crossref"); continue
        if len(by_author[qid]) > 1:
            decide(c, "skipped", "same_author_at_several_positions"); continue
        if len(by_pos[pos]) > 1:
            decide(c, "skipped", "several_authors_claim_this_position"); continue
        if a is None or a == "missing":
            decide(c, "skipped", "author_item_missing"); continue
        if isinstance(a, tuple):
            decide(c, "skipped", "author_item_is_redirect"); continue
        if REQUIRE_HUMAN and "Q5" not in _values(a, "P31"):
            decide(c, "skipped", "author_item_not_human"); continue
        if orcid not in {norm_orcid(v) for v in _values(a, "P496")}:
            decide(c, "skipped", "orcid_no_longer_on_author_item"); continue
        if qid in p50_qids:
            decide(c, "already_linked", "author_already_in_P50"); continue
        if str(pos) in p50_ordinals:
            decide(c, "skipped", "ordinal_already_used_by_P50"); continue

        cr_name = f"{c['cr_given']} {c['cr_family']}".strip()
        cr_split = crossref_split(c["cr_given"], c["cr_family"])
        if not cr_split:
            decide(c, "skipped", "crossref_name_incomplete"); continue
        if not is_latin(cr_name):
            decide(c, "skipped", "crossref_name_not_latin"); continue
        labels = latin_labels(a)
        if not labels:
            decide(c, "skipped", "author_has_no_latin_label"); continue
        good_labels = [l for l in labels if splits_match(name_splits(l), cr_split)]
        if not good_labels:
            decide(c, "skipped", "label_does_not_match_crossref_name"); continue

        # Find the author name string
        if any_ordinals:
            at_pos = at_ordinal.get(str(pos), [])
            if len(at_pos) != 1:
                decide(c, "skipped", "no_string_at_ordinal" if not at_pos
                       else "several_strings_at_ordinal"); continue
            idx = at_pos[0]
            if len(ords_of[idx]) > 1:
                decide(c, "skipped", "string_has_several_ordinals"); continue
        elif REQUIRE_ORDINAL:
            decide(c, "skipped", "paper_strings_have_no_ordinals"); continue
        else:
            hits = [i for i in strings_like(good_labels)
                    if splits_match(name_splits(string_values[i]), cr_split)]
            if len(hits) != 1:
                decide(c, "skipped", "no_unique_name_match_without_ordinals"); continue
            idx = hits[0]
        s = string_values[idx]

        if not is_latin(s):
            decide(c, "skipped", "string_not_latin"); continue
        if not qs_safe(s):
            decide(c, "skipped", "string_has_characters_unsafe_for_quickstatements"); continue
        if not splits_match(name_splits(s), cr_split):
            decide(c, "skipped", "string_does_not_match_crossref_name"); continue
        both = [l for l in good_labels if names_match(s, l)]
        if not both:
            decide(c, "skipped", "string_does_not_match_label"); continue
        if value_counts.get(s, 0) != 1:
            decide(c, "skipped", "identical_string_appears_twice"); continue
        similar = strings_like(both)
        if len(similar) != 1:
            decide(c, "skipped", "several_strings_match_this_person"); continue

        if USE_OPENALEX_VETO and openalex != "skip":
            if openalex is None:
                decide(c, "deferred", "openalex_unavailable"); continue
            if openalex != "missing":
                oa = openalex["orcids"]
                if pos <= len(oa) and oa[pos - 1] and oa[pos - 1] != orcid:
                    decide(c, "skipped", "openalex_has_different_orcid_here"); continue
                if orcid in oa and oa.index(orcid) + 1 != pos:
                    decide(c, "skipped", "openalex_places_orcid_elsewhere"); continue

        if idx in used_statements:
            decide(c, "skipped", "string_claimed_by_two_candidates")
            decide(used_statements[idx], "skipped", "string_claimed_by_two_candidates")
            passing = [p for p in passing if p[0] is not used_statements[idx]]
            continue
        used_statements[idx] = c
        passing.append((c, s, strings[idx]))

    for c, s, st in passing:
        decide(c, "verified", s)
        matches.append((c, s, st))
    # A candidate can be skipped twice (e.g. three candidates claiming one
    # string); keep one decision per candidate.
    final = {}
    for d in decisions:
        final[d[0]] = d
    return list(final.values()), matches


# ----------------------------------------------------------------------------
# QuickStatements commands for a verified match
# ----------------------------------------------------------------------------

class NotRestatable(Exception):
    """The statement can't be written out exactly in V1 syntax (workaround style)."""


def switch_commands(paper_qid, c, s):
    """Standard style: SWITCH the string statement to P50 (keeps qualifiers,
    references, rank and the statement ID), then add P1932 to it."""
    summary = EDIT_SUMMARY.format(orcid=c["orcid"])
    return ["\t".join(["SWITCH_PROPERTY_AND_VALUE", paper_qid, "P2093", f'"{s}"',
                       "P50", c["author_qid"]]) + f" /* {summary} */",
            "\t".join([paper_qid, "P50", c["author_qid"], "P1932", f'"{s}"'])]


_GREGORIAN = "http://www.wikidata.org/entity/Q1985727"
_JULIAN = "http://www.wikidata.org/entity/Q1985786"
_EARTH = "http://www.wikidata.org/entity/Q2"
_ENTITY_URI = re.compile(r"^https?://www\.wikidata\.org/entity/Q(\d+)$")
_DECIMAL = re.compile(r"^[+-]\d+(\.\d+)?$")
_TIME = re.compile(r"^[+-]\d+-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
# globe precisions QS3 can write, and the exact float it stores for each
_COORD_PRECISIONS = {0.000001: "-6", 0.00001: "-5", 0.0001: "-4", 0.001: "-3",
                     0.01: "-2", 0.1: "-1", 1.0: "0", 10.0: "1"}


def _qs3_amount(text):
    """How QS3 re-writes a quantity amount after parsing it."""
    from decimal import Decimal, InvalidOperation
    try:
        d = Decimal(text)
    except InvalidOperation:
        return None
    return f"+{d}" if d >= 0 else f"{d}"


def _plain_float(x):
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    s = repr(float(x))
    if "e" in s.lower():
        s = f"{float(x):.20f}".rstrip("0").rstrip(".")
    return s if re.fullmatch(r"[+-]?[0-9.]+", s) and float(s) == float(x) else None


def v1_value(snak):
    """V1 text for a snak (action-API JSON) that QS3 parses back to exactly
    the same value, or None if there is no such text."""
    kind = snak.get("snaktype")
    if kind in ("somevalue", "novalue"):
        return kind
    if kind != "value":
        return None
    dv = snak.get("datavalue") or {}
    t, v = dv.get("type"), dv.get("value")
    if t == "wikibase-entityid":
        i = (v or {}).get("id", "")
        return i if re.fullmatch(r"[QMPL]\d+|L\d+-[FS]\d+", i) else None
    if t == "string":
        return f'"{v}"' if qs_safe(v) else None
    if t == "monolingualtext":
        lang, text = v.get("language", ""), v.get("text", "")
        return f'{lang}:"{text}"' if re.fullmatch(r"[a-z_-]+", lang) and qs_safe(text) else None
    if t == "time":
        if v.get("timezone", 0) or v.get("before", 0) or v.get("after", 0):
            return None
        tm, prec, cal = v.get("time", ""), v.get("precision"), v.get("calendarmodel")
        if not _TIME.match(tm) or not isinstance(prec, int) or isinstance(prec, bool):
            return None
        if cal == _GREGORIAN:
            suffix = ""
        elif cal == _JULIAN:
            suffix = "/J"
        else:
            m = _ENTITY_URI.match(cal or "")
            if not m:
                return None
            suffix = f"/C{m.group(1)}"
        return f"{tm}/{prec}{suffix}"
    if t == "quantity":
        amounts = [v.get("amount")]
        if ("lowerBound" in v) != ("upperBound" in v):
            return None
        if "lowerBound" in v:
            amounts += [v["lowerBound"], v["upperBound"]]
        for a in amounts:
            if not isinstance(a, str) or not _DECIMAL.match(a) or _qs3_amount(a) != a:
                return None
        unit = v.get("unit", "1")
        if unit == "1":
            u = ""
        else:
            m = _ENTITY_URI.match(unit)
            if not m:
                return None
            u = f"U{m.group(1)}"
        if len(amounts) == 3:
            return f"{amounts[0]}[{amounts[1]},{amounts[2]}]{u}"
        return f"{amounts[0]}{u}"
    if t == "globecoordinate":
        if v.get("altitude") is not None:
            return None
        prec = _COORD_PRECISIONS.get(v.get("precision"))
        lat, lon = _plain_float(v.get("latitude")), _plain_float(v.get("longitude"))
        if prec is None or lat is None or lon is None:
            return None
        globe = v.get("globe", _EARTH)
        if globe == _EARTH:
            g = ""
        else:
            m = _ENTITY_URI.match(globe or "")
            if not m:
                return None
            g = f"/G{m.group(1)}"
        return f"@{lat}/{lon}{g}/{prec}"
    return None


def _ordered_snaks(snaks, order):
    snaks = snaks or {}
    order = list(order or [])
    for p in order + [p for p in snaks if p not in order]:
        for snak in snaks.get(p, []):
            yield p, snak


def workaround_commands(paper_qid, c, s, statement):
    """Workaround style for the QS3 bug: add a new P50 statement that restates
    the string statement's rank, qualifiers (plus P1932) and references, then
    remove the string statement by its ID. Raises NotRestatable when anything
    can't be written out exactly; nothing is written for that match then."""
    sid = statement.get("id") or ""
    # QS3 groups commands by the entity in the statement ID; it must be exact
    if not (sid.startswith(paper_qid + "$") and sid.count("$") == 1 and qs_safe(sid)):
        raise NotRestatable("statement_id_unusable")
    parts = [paper_qid, "P50", c["author_qid"]]
    rank = statement.get("rank", "normal")
    if rank == "preferred":
        parts.append("R+")
    elif rank != "normal":
        raise NotRestatable("statement_rank_not_restatable")
    named_as = f'"{s}"'
    has_named_as = False
    for prop, snak in _ordered_snaks(statement.get("qualifiers"),
                                     statement.get("qualifiers-order")):
        v = v1_value(snak)
        if v is None or not re.fullmatch(r"P\d+", prop):
            raise NotRestatable("qualifier_not_restatable")
        has_named_as |= (prop == "P1932" and v == named_as)
        parts += [prop, v]
    if not has_named_as:
        parts += ["P1932", named_as]
    first_block = True
    for ref in statement.get("references") or []:
        first_part = True
        for prop, snak in _ordered_snaks(ref.get("snaks"), ref.get("snaks-order")):
            v = v1_value(snak)
            if v is None or not re.fullmatch(r"P\d+", prop):
                raise NotRestatable("reference_not_restatable")
            # "S" parts go into one reference; "!S" starts the next reference
            key = ("!S" if first_part and not first_block else "S") + prop[1:]
            parts += [key, v]
            if first_part:
                first_block = False
            first_part = False
    summary = EDIT_SUMMARY.format(orcid=c["orcid"])
    # add first: if "Combine commands" were off and the removal failed, the
    # result is a leftover string, not a lost statement
    return ["\t".join(parts) + f" /* {summary} */",
            "\t".join(["-STATEMENT", sid])]


def command_style():
    return "workaround" if QS3_SWITCH_WORKAROUND else "switch"


def match_commands(paper_qid, c, s, statement, style=None):
    if (style or command_style()) == "workaround":
        return workaround_commands(paper_qid, c, s, statement)
    return switch_commands(paper_qid, c, s)


# ----------------------------------------------------------------------------
# Step 2: verify candidates
# ----------------------------------------------------------------------------

_LAST_VERIFY = [0]   # papers checked by the most recent verify call (even if interrupted)


def _decide(db, cid, paper_qid, outcome, reason, now, matched_string=None):
    if outcome == "verified":
        # a fresh verification: "not yet written" until it is written again
        db.execute("""UPDATE candidates SET status='done', paper_qid=?, outcome='verified',
                      reason='', matched_string=?, decided_at=?, written_at=NULL WHERE id=?""",
                   (paper_qid, matched_string, now, cid))
    else:
        db.execute("""UPDATE candidates SET status='done', paper_qid=?, outcome=?, reason=?,
                      decided_at=? WHERE id=?""", (paper_qid, outcome, reason, now, cid))


def _count(counts, outcome, reason):
    k = reason if outcome == "skipped" else outcome
    counts[k] = counts.get(k, 0) + 1


def _record_paper(db, pqid, doi, p, cs, authors, openalex, counts, now, decisions=None):
    """Store the decisions for one paper (inside the caller's transaction);
    `decisions` if already worked out. Returns 1 if the paper was checked, 0
    if its item is missing."""
    if not isinstance(p, dict):
        for c in cs:
            _decide(db, c["id"], pqid, "skipped", "paper_item_missing_or_redirect", now)
            _count(counts, "skipped", "paper_item_missing_or_redirect")
        return 0
    if decisions is None:
        decisions, _ = evaluate_paper(pqid, doi, p, cs, authors, openalex)
    verified = []
    for cid, outcome, reason in decisions:
        _count(counts, outcome, reason)
        if outcome == "deferred":
            continue  # stays pending
        if outcome == "verified":
            _decide(db, cid, pqid, outcome, "", now, matched_string=reason)
            verified.append(next(c["author_qid"] for c in cs if c["id"] == cid))
        else:
            _decide(db, cid, pqid, outcome, reason, now)
    n_strings = len((p.get("claims") or {}).get("P2093", []))
    db.execute("""INSERT INTO paper_log (paper_qid, revid, checked_at,
                  n_author_strings, n_candidates, n_changed, changed_qids,
                  batch_file, step) VALUES (?,?,?,?,?,?,?,NULL,'verify')""",
               (pqid, p.get("lastrevid"), now, n_strings, len(cs),
                len(verified), " ".join(verified)))
    return 1


def _verify_with_api(http, db, part, counts):
    """Up to WIKIDATA_IDS_PER_REQUEST papers from the live Wikidata API."""
    papers = wd_get_entities(http, [k[0] for k, _ in part], "claims|info")
    author_ids = sorted({c["author_qid"] for _, cs in part for c in cs})
    authors = wd_get_entities(http, author_ids, "claims|labels")
    oa = openalex_for(http, [k[1] for k, _ in part]) if USE_OPENALEX_VETO else {}
    now = iso(utcnow())
    done = 0
    with db:
        for (pqid, doi), cs in part:
            done += _record_paper(db, pqid, doi, papers.get(pqid), cs, authors,
                                  oa.get(doi, "missing"), counts, now)
    return done


def _verify_with_qlever(http, db, work, counts, note):
    """Thousands of papers at once: papers and authors from QLever, then
    OpenAlex only for papers where a candidate passed every other check (it
    can only veto those)."""
    note(f"reading {len(work):,} papers from the query service")
    papers = qlever_papers(http, [k[0] for k, _ in work])
    author_ids = sorted({c["author_qid"] for _, cs in work for c in cs})
    note(f"reading {len(author_ids):,} authors from the query service")
    authors = qlever_authors(http, author_ids)
    note(f"checking {len(work):,} papers")
    # decisions without OpenAlex, by (paper, DOI): an item with two DOIs is
    # in the work list twice, each time with its own candidates
    first = {}
    for (pqid, doi), cs in work:
        p = papers.get(pqid)
        if isinstance(p, dict):
            first[pqid, doi] = evaluate_paper(pqid, doi, p, cs, authors, "skip")[0]
    oa = {}
    if USE_OPENALEX_VETO:
        # candidates that reached the OpenAlex check: passed, or one of two
        # claiming the same string (a veto on one can free the other)
        need = [doi for (pqid, doi), _ in work
                if any(o == "verified" or r == "string_claimed_by_two_candidates"
                       for _, o, r in first.get((pqid, doi), ()))]
        if need:
            note(f"asking OpenAlex about {len(need):,} papers")
            oa = openalex_for(http, need)
    now = iso(utcnow())
    done = 0
    with db:
        for (pqid, doi), cs in work:
            if doi in oa:      # checked again with OpenAlex's answer
                done += _record_paper(db, pqid, doi, papers.get(pqid), cs, authors,
                                      oa[doi], counts, now)
            else:              # no candidate reaches the OpenAlex check
                done += _record_paper(db, pqid, doi, papers.get(pqid), cs, authors,
                                      "skip", counts, now, first.get((pqid, doi)))
    return done


def cmd_verify(args, http=None, db=None):
    """Check pending candidates against QLever, Wikidata and OpenAlex.
    args.max_papers = 0 means no limit. Writes no commands.
    With VERIFY_WITH_QLEVER the papers and authors come from QLever in bulk,
    otherwise from the Wikidata API (50 at a time).
    Returns the number of papers checked."""
    http, db = http or Http(), db or open_db()
    cutoff = cutoff_iso()
    limit = args.max_papers if args.max_papers and args.max_papers > 0 else float("inf")
    counts = {}
    papers_done, last_doi = 0, ""
    _LAST_VERIFY[0] = 0
    total_pending = db.execute(
        "SELECT COUNT(DISTINCT doi) FROM candidates WHERE status='pending'").fetchone()[0]
    if not total_pending:
        log("No candidates are waiting to be verified. Run 'Find candidates' first.")
        return 0
    if total_pending > BULK_DOI_THRESHOLD:
        need = doi_lookups_needed(db, cutoff, total_pending)
        if need > BULK_DOI_THRESHOLD:
            log(f"About {need:,} waiting DOIs haven't been looked up on Wikidata yet.")
            bulk_resolve_dois(http, db)
    use_ql = VERIFY_WITH_QLEVER
    log(f"{total_pending:,} DOIs are waiting. Papers and authors are read from "
        + (("qlever.dev" if USE_QLEVER_DEV else "Wikimedia's query service (QLever)") + " in bulk."
           if use_ql else "the Wikidata API."))
    # bar 1: this run (papers when the run is limited, otherwise every waiting
    # DOI); bar 2 (the window's overall bar): every candidate
    by_papers = limit != float("inf")
    if by_papers:
        prog = Progress(total=int(min(limit, total_pending)), desc="Verifying (this run)",
                        unit="papers")
    else:
        prog = Progress(total=total_pending, desc="Verifying (this run)", unit="DOIs")
    by_status = dict(db.execute("SELECT status, COUNT(*) FROM candidates GROUP BY status"))
    overall = _OverallProgress(sum(by_status.values()), by_status.get("pending", 0),
                               time.time(), what="candidates",
                               needed="were waiting to be verified", did="checked",
                               empty="none yet", none_left="none are waiting")
    buffer = []

    def note(text=""):
        if by_papers and papers_done > prog.n:
            prog.update(papers_done - prog.n)
        checked = sum(v for k, v in counts.items() if k != "deferred")   # deferred: still waiting
        if checked > overall.done:
            overall.add(checked - overall.done)
        prog.set_postfix(f"{papers_done:,} papers, {counts.get('verified', 0):,} verified"
                         + (f"; {text}..." if text else ""))

    def flush():
        nonlocal papers_done
        work = buffer[:]
        buffer.clear()
        if use_ql:
            papers_done += _verify_with_qlever(http, db, work, counts, note)
        else:
            for part in chunks(work, WIKIDATA_IDS_PER_REQUEST):
                check_stop()
                papers_done += _verify_with_api(http, db, part, counts)
                _LAST_VERIFY[0] = papers_done
                note()
        _LAST_VERIFY[0] = papers_done
        note()

    try:
        while papers_done + len(buffer) < limit:
            check_stop()
            dois = [r[0] for r in db.execute(
                "SELECT DISTINCT doi FROM candidates WHERE status='pending' AND doi > ? "
                "ORDER BY doi LIMIT ?", (last_doi, QLEVER_DOIS_PER_QUERY))]
            if not dois:
                break
            last_doi = dois[-1]
            fresh = {r[0] for r in db.execute(
                f"SELECT doi FROM doi_map WHERE looked_up_at > ? AND doi IN "
                f"({','.join('?' * len(dois))})", [cutoff, *dois])}
            need = [d for d in dois if d not in fresh]
            if need:
                resolve_dois(http, db, need)

            rows = db.execute(
                f"""SELECT c.*, m.paper_qid AS map_qid, m.n_matches FROM candidates c
                    JOIN doi_map m ON m.doi = c.doi
                    WHERE c.status='pending' AND c.doi IN ({','.join('?' * len(dois))})""",
                dois).fetchall()
            now = iso(utcnow())
            groups = {}
            with db:
                for r in rows:
                    if r["n_matches"] == 0:
                        _decide(db, r["id"], None, "skipped", "no_wikidata_item_with_this_doi", now)
                        _count(counts, "skipped", "no_wikidata_item_with_this_doi")
                    elif r["n_matches"] > 1:
                        _decide(db, r["id"], None, "skipped", "doi_on_several_items", now)
                        _count(counts, "skipped", "doi_on_several_items")
                    else:
                        groups.setdefault((r["map_qid"], r["doi"]), []).append(dict(r))
            # cooling: papers with matches verified recently wait, so one paper
            # isn't edited twice in quick succession
            cooling = set()
            if groups:
                qids = list({q for q, _ in groups})
                for part in chunks(qids, 500):
                    cooling |= {r[0] for r in db.execute(
                        f"""SELECT paper_qid FROM paper_log WHERE n_changed > 0
                            AND step IN ('process', 'verify') AND checked_at > ?
                            AND paper_qid IN ({','.join('?' * len(part))})""",
                        [cutoff, *part])}
            work = [(k, v) for k, v in groups.items() if k[0] not in cooling]
            if limit != float("inf"):
                work = work[:max(0, int(limit - papers_done - len(buffer)))]
            buffer.extend(work)
            if not by_papers:
                prog.update(len(dois))
            note(f"{len(buffer):,} papers gathered" if use_ql and buffer else "")
            if buffer and (not use_ql or len(buffer) >= QLEVER_DOIS_PER_QUERY):
                flush()
        if buffer:
            flush()
    finally:
        prog.close()
        log(f"Verified {papers_done:,} papers.")
        for k, v in sorted(counts.items(), key=lambda kv: -kv[1]):
            log(f"  {v:>8}  {k}")
        n_new = db.execute("""SELECT COUNT(*) FROM candidates WHERE outcome='verified'
                              AND written_at IS NULL""").fetchone()[0]
        log(f"{n_new} verified matches are waiting to be written "
            "(step 3, Write QuickStatements).")
    return papers_done


# ----------------------------------------------------------------------------
# Step 3: write QuickStatements
# ----------------------------------------------------------------------------

class BatchWriter:
    def __init__(self, suffix=""):
        self.f, self.path, self.papers, self.suffix = None, None, 0, suffix
        self.files = []

    def write(self, lines):
        if self.f is None or self.papers >= MAX_PAPERS_PER_FILE:
            self.close()
            ensure_dir(output_dir())
            stamp = utcnow().strftime("%Y%m%d_%H%M%S")
            n = 0
            while True:
                name = f"qs3_batch_{stamp}{self.suffix}{'_' + str(n) if n else ''}.txt"
                self.path = os.path.join(output_dir(), name)
                if not os.path.exists(self.path):
                    break
                n += 1
            self.f = open(self.path, "w", encoding="utf-8", newline="\n")
            self.papers = 0
            self.files.append(os.path.basename(self.path))
        self.f.write("\n".join(lines) + "\n")
        self.f.flush()
        self.papers += 1
        return os.path.basename(self.path)

    def close(self):
        if self.f:
            self.f.close()
            self.f = None


GENERATE_SELECTIONS = {
    "new": "verified matches not yet written to a file",
    "written": "verified matches already written to a file, not yet seen on Wikidata",
    "file": "verified matches from one earlier file",
    "all": "every verified match",
}


def _selection_sql(args):
    """WHERE clause + parameters for the matches args selects."""
    sel = args.select
    if sel == "new":
        return "written_at IS NULL", []
    if sel == "written":
        days = getattr(args, "older_than", 0) or 0
        if days > 0:
            return "written_at IS NOT NULL AND written_at < ?", \
                [iso(utcnow() - timedelta(days=days))]
        return "written_at IS NOT NULL", []
    if sel == "file":
        name = os.path.basename((getattr(args, "file", "") or "").strip())
        if not name:
            raise UserError("Choose the earlier file whose matches should be written again.")
        return "id IN (SELECT candidate_id FROM exports WHERE batch_file = ?)", [name]
    if sel == "all":
        return "1", []
    raise UserError(f"Unknown selection '{sel}'")


def written_files(db=None):
    """Earlier QS files: [(name, matches in it, of those still verified, written_at)]."""
    db = db or open_db()
    return [tuple(r) for r in db.execute(
        """SELECT e.batch_file, COUNT(*),
                  SUM(CASE WHEN c.outcome = 'verified' THEN 1 ELSE 0 END), MIN(e.written_at)
           FROM exports e JOIN candidates c ON c.id = e.candidate_id
           GROUP BY e.batch_file ORDER BY MIN(e.written_at) DESC""")]


def cmd_generate(args, http=None, db=None):
    """Write QuickStatements for verified matches.

    args.select     new | written | file | all   (see GENERATE_SELECTIONS)
    args.file       file name, for select=file
    args.older_than for select=written: only matches last written at least
                    this many days ago (0 = any)
    args.max_papers 0 = no limit
    args.check_only re-check and update the status only; write no file

    Every selected paper is re-read live from Wikidata and the checks are run
    again (without OpenAlex, which was consulted when verifying). Matches whose
    author is now in P50 are marked 'applied' if they had been written before,
    'already_linked' otherwise; matches that no longer pass are skipped."""
    http, db = http or Http(), db or open_db()
    where, params = _selection_sql(args)
    check_only = bool(getattr(args, "check_only", False))
    style = command_style()
    rows = [dict(r) for r in db.execute(
        f"""SELECT * FROM candidates WHERE status='done' AND outcome='verified'
            AND paper_qid IS NOT NULL AND {where} ORDER BY paper_qid, doi, id""", params)]
    if args.select == "file":
        total = db.execute("SELECT COUNT(DISTINCT candidate_id) FROM exports WHERE batch_file=?",
                           params).fetchone()[0]
        if not total:
            raise UserError(f"No matches were recorded for a file named '{params[0]}'.")
        if total > len(rows):
            log(f"{total - len(rows)} of the {total} matches in {params[0]} are no longer "
                "verified (applied, already linked or skipped since) and are left out.")
    groups = {}
    for r in rows:
        groups.setdefault((r["paper_qid"], r["doi"]), []).append(r)
    work = list(groups.items())
    limit = args.max_papers if args.max_papers and args.max_papers > 0 else 0
    if limit:
        papers_seen, cut = set(), len(work)
        for i, ((pqid, _), _) in enumerate(work):
            papers_seen.add(pqid)
            if len(papers_seen) > limit:
                cut = i
                break
        work = work[:cut]
    what = GENERATE_SELECTIONS[args.select]
    if not work:
        log(f"Nothing to do: there are no {what}.")
        return 0
    n_papers = len({k[0] for k, _ in work})
    log(f"{'Re-checking' if check_only else 'Writing'} {sum(len(v) for _, v in work)} "
        f"{what} on {n_papers} papers"
        + ("" if check_only else f" (command style: {STYLE_NAMES[style]})") + ".")
    writer = None if check_only else BatchWriter("_workaround" if style == "workaround" else "")
    counts = {}
    papers_done = 0
    prog = Progress(total=n_papers, desc="Re-checking" if check_only else "Writing",
                    unit="papers")
    try:
        for part in _chunks_by_paper(work, WIKIDATA_IDS_PER_REQUEST):
            check_stop()
            papers = wd_get_entities(http, sorted({k[0] for k, _ in part}), "claims|info")
            author_ids = sorted({c["author_qid"] for _, cs in part for c in cs})
            authors = wd_get_entities(http, author_ids, "claims|labels")
            now = iso(utcnow())
            with db:
                for (pqid, doi), cs in part:
                    p = papers.get(pqid)
                    if not isinstance(p, dict):
                        for c in cs:
                            _decide(db, c["id"], pqid, "skipped",
                                    "paper_item_missing_or_redirect", now)
                            _count(counts, "skipped", "paper_item_missing_or_redirect")
                        continue
                    decisions, matches = evaluate_paper(pqid, doi, p, cs, authors, "skip")
                    by_id = {c["id"]: c for c in cs}
                    lines, written = [], []
                    if not check_only:
                        for c, s, st in matches:
                            try:
                                lines += match_commands(pqid, c, s, st, style)
                                written.append((c, s))
                            except NotRestatable as e:
                                counts[f"not_written: {e}"] = counts.get(f"not_written: {e}", 0) + 1
                    batch_name = writer.write(lines) if lines else None
                    written_ids = {c["id"] for c, _ in written}
                    for cid, outcome, reason in decisions:
                        c = by_id[cid]
                        if outcome == "verified":
                            if cid in written_ids:
                                db.execute("""UPDATE candidates SET matched_string=?,
                                              decided_at=?, written_at=?, batch_file=?,
                                              times_written=times_written+1 WHERE id=?""",
                                           (reason, now, now, batch_name, cid))
                                db.execute("""INSERT INTO exports (candidate_id, paper_qid,
                                              batch_file, written_at, style)
                                              VALUES (?,?,?,?,?)""",
                                           (cid, pqid, batch_name, now, style))
                                _count(counts, "written", "")
                            else:
                                db.execute("UPDATE candidates SET matched_string=?, decided_at=? "
                                           "WHERE id=?", (reason, now, cid))
                                if check_only:
                                    _count(counts, "still_verified", "")
                        elif outcome == "already_linked" and c["times_written"]:
                            _decide(db, cid, pqid, "applied", "author_in_P50_after_writing", now)
                            _count(counts, "applied", "")
                        else:
                            _decide(db, cid, pqid, outcome, reason, now)
                            _count(counts, outcome, reason)
                    changed = [by_id[cid]["author_qid"] for cid in written_ids]
                    n_strings = len((p.get("claims") or {}).get("P2093", []))
                    db.execute("""INSERT INTO paper_log (paper_qid, revid, checked_at,
                                  n_author_strings, n_candidates, n_changed, changed_qids,
                                  batch_file, step) VALUES (?,?,?,?,?,?,?,?,?)""",
                               (pqid, p.get("lastrevid"), now, n_strings, len(cs),
                                len(changed), " ".join(changed), batch_name,
                                "recheck" if check_only else "generate"))
            papers_done += len({k[0] for k, _ in part})
            prog.update(len({k[0] for k, _ in part}))
            prog.set_postfix(", ".join(f"{counts[k]} {k}" for k in
                                       ("written", "applied", "still_verified") if k in counts))
    finally:
        prog.close()
        if writer:
            writer.close()
        log(f"Re-checked {papers_done} papers live on Wikidata.")
        labels = {"written": "written to a file", "applied": "applied (author now in P50)",
                  "still_verified": "still verified (not written: re-check only)",
                  "already_linked": "already linked by someone else"}
        for k, v in sorted(counts.items(), key=lambda kv: -kv[1]):
            log(f"  {v:>8}  {labels.get(k, k)}")
        if any(k.startswith("not_written") for k in counts):
            log("Matches marked not_written can't be restated exactly in the workaround "
                "style; they stay verified and can be written in the SWITCH style later.")
        if writer and writer.files:
            log("QuickStatements commands written to: " + ", ".join(writer.files)
                + f"  (folder: {output_dir()})")
            log("Upload in QuickStatements 3 with \"Combine commands\" switched ON.")
        elif not check_only:
            log("No file written.")
    return papers_done


STYLE_NAMES = {"switch": "SWITCH_PROPERTY_AND_VALUE",
               "workaround": "QS3 workaround (add P50 + remove string by statement ID)"}


def _chunks_by_paper(work, n):
    """Split [((paper, doi), cands)] into parts with at most n distinct papers,
    never splitting one paper across parts."""
    part, papers = [], set()
    for item in work:
        pqid = item[0][0]
        if pqid not in papers and len(papers) >= n:
            yield part
            part, papers = [], set()
        part.append(item)
        papers.add(pqid)
    if part:
        yield part


# ----------------------------------------------------------------------------
# Long runs
# ----------------------------------------------------------------------------

def parse_deadline(hours=None, until=None):
    """Epoch seconds for --hours N or --until HH:MM (local time, next occurrence)."""
    if until:
        m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", until)
        if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
            raise UserError(f"'{until}' is not a time like 07:30")
        now = datetime.now()
        t = now.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
        if t <= now:
            t += timedelta(days=1)
        return t.timestamp()
    if hours:
        return time.time() + float(hours) * 3600
    return None


LONGRUN_STEPS = ("harvest", "verify")


class _OverallProgress:
    """Progress over everything there is to do, as two percentages: how much
    of the whole needed doing when the run started, and how much of that this
    run has done so far. Shown as the window's second bar (OVERALL_HOOK).
    Used for the ORCIDs to search (long run), the files of a Crossref data
    file and the candidates waiting for step 2."""

    def __init__(self, total, left_at_start, started, what="ORCIDs",
                 needed="needed searching", did="searched", empty=None, none_left=None):
        self.pool, self.left_at_start = total, left_at_start
        self.done, self.started = 0, started
        self.what, self.needed, self.did = what, needed, did
        self.empty = empty or "the ORCID list is empty"
        self.none_left = none_left or (f"every one of the {total:,} was searched within the "
                                       f"last {RECHECK_DAYS} days")
        self.add(0)

    @classmethod
    def orcids(cls, db, started):
        return cls(*harvest_pool(db), started)

    def add(self, n):
        self.done += n
        if OVERALL_HOOK is not None:
            OVERALL_HOOK(self.text(), self.done, max(self.left_at_start, 1))

    def text(self):
        if not self.pool:
            return f"All {self.what}: {self.empty}."
        if not self.left_at_start:
            return f"All {self.what}: {self.none_left}."
        need = self.left_at_start / self.pool
        part = min(self.done / self.left_at_start, 1.0)
        out = (f"All {self.what}: {need:.1%} {self.needed} when this run started "
               f"({self.left_at_start:,} of {self.pool:,}). "
               f"This run: {part:.1%} of those {self.did} ({self.done:,})")
        secs = time.time() - self.started
        if self.done and secs > 60:
            rest = (self.left_at_start - self.done) / (self.done / secs)
            out += f"; about {_duration(rest)} more at this pace"
        return out + "."


def _duration(secs):
    if secs < 60:
        return f"{max(secs, 1):.0f} s"
    if secs < 3600:
        return f"{max(secs / 60, 1):.0f} min"
    if secs < 2 * 86400:
        return f"{secs / 3600:.1f} h"
    return f"{secs / 86400:.1f} days"


def cmd_longrun(args):
    """Repeat the chosen steps (Find candidates and/or Verify candidates) until
    the deadline, the Stop button, or until there is nothing left to do.
    Service outages are waited out. Writing QuickStatements is never part of
    a long run."""
    global DEADLINE
    steps = [s for s in LONGRUN_STEPS if s in (args.steps or ())]
    if not steps:
        raise UserError("Choose at least one step for the long run.")
    do_harvest, do_verify = "harvest" in steps, "verify" in steps
    DEADLINE = parse_deadline(args.hours, args.until)
    http, db = Http(), open_db()
    started = time.time()
    totals = {"orcids": 0, "papers": 0}
    when = (datetime.fromtimestamp(DEADLINE).strftime("%a %H:%M") if DEADLINE
            else "nothing is left to do (or Stop is pressed)")
    names = {"harvest": "find candidates", "verify": "verify candidates"}
    log(f"Long run ({' + '.join(names[s] for s in steps)}) started; it stops at {when}.")
    cycle = 0
    stage = None
    try:
        # refresh the ORCID list first if it is missing or old
        if do_harvest and args.refresh_days and args.refresh_days > 0:
            row = db.execute("SELECT value FROM meta WHERE key='orcids_refreshed'").fetchone()
            old = (row is None or datetime.strptime(row[0], "%Y-%m-%dT%H:%M:%SZ")
                   .replace(tzinfo=timezone.utc) < utcnow() - timedelta(days=args.refresh_days))
            if old:
                log("ORCID list is missing or older than "
                    f"{args.refresh_days} days; refreshing it first.")
                cmd_refresh_orcids(args)
        overall = _OverallProgress.orcids(db, started) if do_harvest else None
        while True:
            check_stop()
            cycle += 1
            log(f"\n=== Cycle {cycle} ({datetime.now().strftime('%H:%M')}) ===")
            pending = lambda: db.execute("SELECT COUNT(*) FROM candidates "  # noqa: E731
                                         "WHERE status='pending'").fetchone()[0]
            pending_before = pending()
            n_orcids = n_papers = 0
            try:
                if do_harvest:
                    stage = "harvest"
                    n_orcids = cmd_harvest(types_ns(orcids=args.orcids, on_batch=overall.add),
                                           http, db)
                    totals["orcids"] += n_orcids
                    log(overall.text())
                if do_verify:
                    stage = "verify"
                    n_papers = cmd_verify(types_ns(max_papers=0), http, db)
                    totals["papers"] += n_papers
                stage = None
            except ServiceError as e:
                if stage == "verify":           # count papers checked before the error
                    totals["papers"] += _LAST_VERIFY[0]
                stage = None
                log(f"Service problem: {e}\nWaiting {args.outage_wait} minutes, then trying again.")
                pause(args.outage_wait * 60)
                continue
            if do_harvest and not do_verify and n_orcids == 0:
                log("Every ORCID has been searched recently; nothing left to find.")
                break
            if do_verify and not do_harvest:
                left = pending()
                if left == 0 or n_papers == 0 or left >= pending_before:
                    log("Nothing left to verify right now"
                        + (f" ({left} candidates wait for cooling or OpenAlex)." if left else "."))
                    break
            if do_harvest and do_verify and n_orcids == 0:
                if n_papers == 0 or pending() == 0:
                    log("Nothing left to find or verify right now.")
                    break
    except StopRequested as e:
        if stage == "verify":
            totals["papers"] += _LAST_VERIFY[0]
        log(f"\nLong run stopped: {e}.")
    finally:
        DEADLINE = None
        hrs = (time.time() - started) / 3600
        log(f"Long run finished after {hrs:.1f} h: {totals['orcids']} ORCIDs searched, "
            f"{totals['papers']} papers verified over {cycle} cycle(s).")
        if do_verify:
            n_new = db.execute("""SELECT COUNT(*) FROM candidates WHERE outcome='verified'
                                  AND written_at IS NULL""").fetchone()[0]
            log(f"{n_new} verified matches are waiting to be written (Write QuickStatements).")
    return totals


def types_ns(**kw):
    return argparse.Namespace(**kw)


def cmd_stats(args):
    db = open_db()
    def q(sql, *p):
        row = db.execute(sql, p).fetchone()
        return row[0] if row and row[0] is not None else "never"
    print(f"ORCID list refreshed:   {q('SELECT value FROM meta WHERE key=?', 'orcids_refreshed')}")
    print(f"ORCID holders:          {q('SELECT COUNT(DISTINCT qid) FROM orcid_holders')}")
    print(f"ORCIDs on 2+ items:     {q('SELECT COUNT(DISTINCT orcid) FROM orcid_holders WHERE multi=1')}")
    print(f"ORCIDs searched:        {q('SELECT COUNT(*) FROM orcid_progress')}")
    print(f"Candidates found:       {q('SELECT COUNT(*) FROM candidates')}")
    print(f"  waiting to be verified: {q('SELECT COUNT(*) FROM candidates WHERE status=?', 'pending')}")
    print(f"Papers visited:         {q('SELECT COUNT(DISTINCT paper_qid) FROM paper_log')}")
    print(f"Verified matches:       {q('SELECT COUNT(*) FROM candidates WHERE outcome=?', 'verified')}")
    print(f"  not yet written:      "
          f"{q('SELECT COUNT(*) FROM candidates WHERE outcome=? AND written_at IS NULL', 'verified')}")
    print(f"  written, not yet seen on Wikidata: "
          f"{q('SELECT COUNT(*) FROM candidates WHERE outcome=? AND written_at IS NOT NULL', 'verified')}")
    print(f"Applied (seen on Wikidata after writing): "
          f"{q('SELECT COUNT(*) FROM candidates WHERE outcome=?', 'applied')}")
    print(f"QuickStatements files written: {q('SELECT COUNT(DISTINCT batch_file) FROM exports')}")
    print("All outcomes:")
    for row in db.execute("""SELECT COALESCE(CASE WHEN outcome='skipped' THEN reason
                             ELSE outcome END, '(waiting to be verified)') k, COUNT(*) n
                             FROM candidates GROUP BY k ORDER BY n DESC"""):
        print(f"  {row['n']:>8}  {row['k']}")


def cmd_export_logs(args):
    db = open_db()
    for name, sql in [
        ("paper_log", "SELECT * FROM paper_log ORDER BY checked_at, id"),
        ("decisions", """SELECT decided_at, paper_qid, doi, position, author_qid, orcid,
                         cr_given, cr_family, authenticated, outcome, reason, matched_string,
                         written_at, times_written, batch_file
                         FROM candidates WHERE status='done' ORDER BY decided_at, id"""),
        ("files_written", """SELECT e.written_at, e.batch_file, e.style, e.paper_qid,
                             c.author_qid, c.orcid, c.matched_string, c.outcome AS outcome_now
                             FROM exports e JOIN candidates c ON c.id = e.candidate_id
                             ORDER BY e.written_at, e.id"""),
        ("duplicate_orcids", """SELECT orcid, GROUP_CONCAT(qid, ' ') AS items FROM orcid_holders
                                WHERE multi = 1 GROUP BY orcid ORDER BY orcid"""),
        ("duplicate_dois", """SELECT doi, all_qids AS items, looked_up_at FROM doi_map
                              WHERE n_matches > 1 ORDER BY doi"""),
    ]:
        total = db.execute(f"SELECT COUNT(*) FROM ({sql})").fetchone()[0]
        cur = db.execute(sql)
        prog = Progress(total=total, desc=f"Writing {name}.ods", unit="rows")
        path = write_report(name, [d[0] for d in cur.description], cur, progress=prog)
        prog.close()
        print(f"Wrote {path} ({total:,} row{'s' if total != 1 else ''})")
    report_crossref_too_large(db)


def cmd_selftest(args):
    yes = [
        ("Mateo Alexander Husar Garcia", "M.A.H. Garcia"),
        ("Mateo Alexander Husar Garcia", "M. A. H. Garcia"),
        ("Mateo Alexander Husar Garcia", "MAH Garcia"),
        ("Mateo Alexander Husar Garcia", "M A H Garcia"),
        ("Mateo Alexander Husar Garcia", "Mateo A. H. Garcia"),
        ("Mateo Alexander Husar Garcia", "Mateo AH Garcia"),
        ("Mateo Alexander Husar Garcia", "Garcia, Mateo A. H."),
        ("John Adams Smith", "Smith JA"),
        ("John Adams Smith", "Smith, J. A."),
        ("John Smith", "J. A. Smith"),
        ("José Álvarez", "Jose Alvarez"),
        ("Jean-Pierre Dupont", "J.-P. Dupont"),
        ("Ludwig van Beethoven", "L. van Beethoven"),
        ("Seán O'Brien", "S. OBrien"),
        ("Jürgen Groß", "J. Gross"),
        ("John Smith Jr.", "J. Smith"),
        ("Mateo Husar Garcia", "M. Husar"),
    ]
    no = [
        ("John Smith", "Jane Smith"),
        ("John Smith", "J. Smyth"),
        ("John Adams Smith", "J. B. Smith"),
        ("John Smith", "Smith"),
        ("John Smith", "K. Smith"),
        ("Anna Kowalska", "A. Kowalski"),
    ]
    bad = 0
    for a, b in yes:
        ok = names_match(a, b)
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} match     {a!r} ~ {b!r}")
    for a, b in no:
        ok = not names_match(a, b)
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} no match  {a!r} !~ {b!r}")
    for s, latin in [("Иван Петров", False), ("Zoë Ñúñez", True), ("王小明", False)]:
        ok = is_latin(s) == latin
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} latin={latin}  {s!r}")
    print("All name tests passed." if not bad else f"{bad} name tests FAILED.")
    return bad


def cmd_files(args):
    rows = written_files()
    if not rows:
        print("No QuickStatements files written yet.")
        return
    print("written (UTC)          matches  still verified  file")
    for name, n, still, when in rows:
        print(f"{when:<22} {n:>7}  {still:>14}  {name}")


def check_config():
    if "example.org" in CONTACT_EMAIL or WIKIDATA_USERNAME == "YourUsername":
        raise UserError("Set CONTACT_EMAIL and WIKIDATA_USERNAME first (Settings tab, or "
                        "the top of the script / linker_settings.json).")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--settings", default=SETTINGS_FILE,
                    help=f"settings file to use (default {SETTINGS_FILE})")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("refresh-orcids", help="step 0: download all Wikidata ORCID holders from QLever")
    h = sub.add_parser("harvest", aliases=["find"],
                       help="step 1, find candidates: query Crossref for the next N ORCIDs")
    h.add_argument("--orcids", type=int, default=1000)
    h.add_argument("--dump", metavar="FOLDER",
                   help="read a Crossref public data file (folder of .jsonl.gz files) "
                        "instead of asking the Crossref API; covers every ORCID at once")
    p = sub.add_parser("verify", aliases=["process"],
                       help="step 2, verify candidates against QLever, Wikidata and OpenAlex "
                            "(writes no commands)")
    p.add_argument("--max-papers", type=int, default=0, help="0 = no limit")
    g = sub.add_parser("generate", aliases=["write"],
                       help="step 3, write QuickStatements for verified matches")
    g.add_argument("--select", choices=list(GENERATE_SELECTIONS), default="new",
                   help="; ".join(f"{k}: {v}" for k, v in GENERATE_SELECTIONS.items()))
    g.add_argument("--file", help="with --select file: the earlier file's name")
    g.add_argument("--older-than", type=int, default=0,
                   help="with --select written: only matches written at least this many "
                        "days ago (0 = any)")
    g.add_argument("--max-papers", type=int, default=0, help="0 = no limit")
    g.add_argument("--check-only", action="store_true",
                   help="re-check live Wikidata and update the status; write no file")
    g.add_argument("--workaround", action="store_true",
                   help="use the QS3 workaround style this time (see QS3_SWITCH_WORKAROUND)")
    sub.add_parser("files", help="list earlier QuickStatements files")
    lr = sub.add_parser("longrun", help="repeat steps 1 and/or 2 until a time limit")
    gr = lr.add_mutually_exclusive_group()
    gr.add_argument("--hours", type=float, help="stop after this many hours")
    gr.add_argument("--until", help="stop at this local time, e.g. 07:00")
    lr.add_argument("--steps", default="harvest,verify",
                    help="comma-separated: harvest, verify, or both (default)")
    lr.add_argument("--orcids", type=int, default=1000, help="ORCIDs per cycle")
    lr.add_argument("--refresh-days", type=int, default=0,
                    help="refresh the ORCID list first if older than this (0 = never)")
    lr.add_argument("--outage-wait", type=int, default=15,
                    help="minutes to wait after a service outage before retrying")
    sub.add_parser("stats", help="summary of the local database")
    sub.add_parser("export-logs", help="write paper log, decisions, files written and the "
                                       "duplicate lists as .ods spreadsheets")
    sub.add_parser("selftest", help="run the name-matching tests (no network)")
    args = ap.parse_args(argv)

    try:
        load_settings(args.settings)
    except UserError as e:
        sys.exit(str(e))
    except (ValueError, json.JSONDecodeError) as e:
        sys.exit(f"Could not read {args.settings}: {e}")
    for stream in (sys.stdout, sys.stderr):   # redirected output on Windows is cp1252
        try:
            stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError):
            pass
    cmd = {"find": "harvest", "process": "verify", "write": "generate"}.get(args.cmd, args.cmd)
    if cmd == "harvest" and args.dump:      # offline: no contact details needed
        cmd, args.path = "scan-dump", args.dump
    if cmd == "selftest":
        sys.exit(1 if cmd_selftest(args) else 0)
    if cmd == "longrun":
        args.steps = [x.strip() for x in args.steps.split(",") if x.strip()]
        bad = [x for x in args.steps if x not in LONGRUN_STEPS]
        if bad:
            sys.exit(f"Unknown step(s) for --steps: {', '.join(bad)} (use harvest, verify)")
    if cmd == "generate" and args.workaround:
        globals()["QS3_SWITCH_WORKAROUND"] = True
    try:
        if cmd in ("refresh-orcids", "harvest", "verify", "generate", "longrun"):
            check_config()
        {"refresh-orcids": cmd_refresh_orcids, "harvest": cmd_harvest, "scan-dump": cmd_scan_dump,
         "verify": cmd_verify, "generate": cmd_generate, "longrun": cmd_longrun,
         "files": cmd_files, "stats": cmd_stats, "export-logs": cmd_export_logs}[cmd](args)
    except UserError as e:
        sys.exit(str(e))
    except StopRequested as e:
        sys.exit(f"\nStopped ({e}). Progress so far is saved.")
    except ServiceError as e:
        sys.exit(f"\nStopped: {e}\nProgress so far is saved; run the same command again later.")
    except KeyboardInterrupt:
        sys.exit("\nInterrupted. Progress so far is saved.")


if __name__ == "__main__":
    main()
