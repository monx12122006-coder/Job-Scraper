"""
Combined job scraper  ->  Capgemini + Hexaware + PwC + Birlasoft + eClerx
=========================================================================
Pick the company in the terminal. All other settings live in config.py.

    python job_scraper.py Capgemini
    python job_scraper.py Hexaware
    python job_scraper.py PwC
    python job_scraper.py Birlasoft
    python job_scraper.py eClerx
    python job_scraper.py all            <- all five companies

No questions are asked in the terminal.

Output files (in config.OUTPUT_DIR):
    all_jobs.csv            <- ONE file with the jobs of every company
    jobs.db                 <- SQLite database, table "jobs"

Running one company only updates that company's rows in all_jobs.csv.
The other companies' saved rows are never deleted.

Setup (run once):
    pip install playwright beautifulsoup4 pandas requests
    playwright install chromium          (only PwC needs the browser)

Re-running is safe: jobs already saved are skipped (resume support).

How the file is organised
    1. SETTINGS        - read from config.py
    2. HELPERS         - small shared functions (cleaning, dates, experience, HTTP, browser)
    3. Store           - reads / appends / dedupes the rows of one site inside all_jobs.csv
    4. Scraper classes - one class per website (each one only has to implement run())
    5. Database        - SQLite storage
    6. main()          - checks config, runs the chosen scrapers, final summary
"""

import argparse
import difflib
import html
import json
import os
import random
import re
import sqlite3
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import pandas as pd
import requests
from bs4 import BeautifulSoup
from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

# ============================ 1. SETTINGS ================================
# Everything comes from config.py - edit that file, not this one.
from config import (
    COUNTRY, COUNTRY_CODES, COUNTRY_ONLY,
    KEYWORDS as CONFIG_KEYWORDS, MATCH_DESCRIPTION,
    DAYS_BACK, KEEP_IF_NO_DATE, DATE_DAY_FIRST, RESCRAPE_MISSING_DATES,
    EXCLUDE_KEYWORDS, CITIES, MY_EXPERIENCE_YEARS, KEEP_IF_NO_EXPERIENCE,
    MAX_JOBS_PER_COMPANY, AUTO_RETRY_WITH_SUGGESTION,
    HEADLESS, MIN_DELAY, MAX_DELAY, RETRIES, PAGE_LOAD_TIMEOUT_MS, HTTP_TIMEOUT, WORKERS,
    USER_AGENT, DEBUG_SAVE_RAW, DEBUG_DIR,
    OUTPUT_DIR, MERGED_CSV, SAVE_TO_SQL, DB_PATH, DB_TABLE, COLUMNS,
    CAPGEMINI, PWC, HEXAWARE, ECLERX, BIRLASOFT,
)

KEYWORDS = []      # runtime list, filled in main() from config.KEYWORDS (do not edit here)

MAX_LISTING_PAGES = 500      # absolute safety stop when a site has "max_pages": None


def out_path(filename):
    """Put an output file inside OUTPUT_DIR ("" = current folder)."""
    return os.path.join(OUTPUT_DIR, filename) if OUTPUT_DIR else filename
# ========================================================================


# =============================== 2. HELPERS =============================
class LimitReached(Exception):
    """Raised by emit() when MAX_JOBS_PER_COMPANY new jobs have been collected."""


class HttpError(Exception):
    """A request failed for good (after retries, or with a non-retryable status)."""


def pause():
    time.sleep(random.uniform(MIN_DELAY, MAX_DELAY))


def clean_text(raw):
    """Escaped/raw HTML -> one clean line of plain text."""
    text = raw or ""
    for _ in range(3):                        # unescape until stable (&amp;lt; etc.)
        unescaped = html.unescape(text)
        if unescaped == text:
            break
        text = unescaped
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|li|ul|ol|h[1-6]|tr)>", "\n", text)
    text = re.sub(r"(?i)<li[^>]*>", "• ", text)
    text = BeautifulSoup(text, "html.parser").get_text()
    text = text.replace("\xa0", " ").replace("Â", " ")
    return " ".join(text.split())             # collapse everything into one paragraph


def parse_experience(text):
    """'3-5 years' / '5+ years' / '2 to 4 yrs'  ->  (min, max) as strings."""
    text = text or ""
    m = (re.search(r"years? of experience[^0-9]{0,40}(\d+)\s*(?:\+|(?:-|–|to)\s*(\d+))?", text, re.I)
         or re.search(r"(\d+)\s*(?:\+|(?:-|–|to)\s*(\d+))?\s*(?:years|yrs)", text, re.I))
    if not m:
        return "", ""
    return m.group(1), m.group(2) or ""


# ---------------------------- dates -> YYYY-MM-DD -----------------------
_TEXT_DATE_FORMATS = (
    "%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%B %d %Y",
    "%d %b %Y", "%d %B %Y", "%d-%b-%Y", "%d-%B-%Y", "%d/%b/%Y", "%d-%b-%y",
    "%a %b %d %H:%M:%S UTC %Y", "%a %b %d %H:%M:%S GMT %Y",
    "%a, %d %b %Y %H:%M:%S GMT", "%a, %d %b %Y",
)


def _make_date(year, month, day):
    try:
        return date(int(year), int(month), int(day))
    except (ValueError, TypeError):
        return None


def _epoch_date(value):
    try:
        value = float(value)
        if value > 1e11:                       # milliseconds
            value /= 1000.0
        return datetime.fromtimestamp(value, tz=timezone.utc).date()
    except (ValueError, OverflowError, OSError):
        return None


def _parse_date_text(text):
    text = " ".join(str(text).split())
    if not text:
        return None
    # 2026-12-05 / 2026-12-05T00:00:00Z / 2026-12-05T00:00:00.000+0000 / 2026/12/05
    m = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:$|[T\s,])", text)
    if m:
        return _make_date(*m.groups())
    # 05/12/2026, 05-12-2026 (day/month order: see DATE_DAY_FIRST; obvious cases are exact)
    m = re.match(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})(?:$|[T\s,])", text)
    if m:
        a, b, year = int(m.group(1)), int(m.group(2)), m.group(3)
        if a > 12:
            return _make_date(year, b, a)
        if b > 12:
            return _make_date(year, a, b)
        return _make_date(year, b, a) if DATE_DAY_FIRST else _make_date(year, a, b)
    if re.fullmatch(r"\d{13}|\d{10}", text):
        return _epoch_date(text)
    if re.fullmatch(r"\d{8}", text):
        return _make_date(text[:4], text[4:6], text[6:])
    cleaned = re.sub(r"(?<=\d)(?:st|nd|rd|th)\b", "", text, flags=re.I).replace(" ,", ",")
    for fmt in _TEXT_DATE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    # "Sat Dec 05 00:00:00 IST 2026" (any time-zone word), "Dec 5, 2026 ..." or "5 Dec 2026 ..."
    # found inside longer text
    m = re.search(r"\b([A-Za-z]{3})[a-z]*\s+(\d{1,2})\s+\d{2}:\d{2}:\d{2}\s+[A-Za-z0-9+:-]+\s+(\d{4})", cleaned)
    if m:
        mon, day, year = m.groups()
    else:
        m = re.search(r"\b([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2}),?\s+(\d{4})", cleaned)
        if m:
            mon, day, year = m.groups()
        else:
            m = re.search(r"\b(\d{1,2})\s+([A-Za-z]{3})[a-z]*\.?,?\s+(\d{4})", cleaned)
            if not m:
                return None
            day, mon, year = m.groups()
    try:
        return datetime.strptime(f"{mon} {day} {year}", "%b %d %Y").date()
    except ValueError:
        return None


def normalize_date(value):
    """
    Any date the sites give (ISO with time/zone, 'Oct 25, 2026', '25-Oct-2026',
    'Sat Dec 05 00:00:00 UTC 2026', 25/10/2026, epoch seconds/milliseconds)
    -> 'YYYY-MM-DD'.  Returns "" when it is missing, unreadable or not plausible
    (before year 2000 or more than 2 days in the future). Never invents a date.
    """
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, datetime):
        d = value.date()
    elif isinstance(value, date):
        d = value
    elif isinstance(value, (int, float)):
        d = _epoch_date(value)
    else:
        d = _parse_date_text(value)
    if d is None or d.year < 2000 or d > date.today() + timedelta(days=2):
        return ""
    return d.isoformat()


def first_valid_date(candidates):
    """[(label, raw_value), ...] -> (iso_date, label, problems). First readable date wins."""
    problems = []
    for label, raw in candidates:
        if raw in (None, "", [], {}):
            continue
        iso = normalize_date(raw)
        if iso:
            return iso, label, problems
        problems.append(f"{label}={str(raw)[:40]!r} unreadable")
    return "", "", problems


def html_posted_date(soup):
    """datePosted from a job page: meta itemprop, JSON-LD JobPosting, itemprop element."""
    candidates = []
    for tag in soup.select("meta[itemprop='datePosted']"):
        candidates.append(("meta datePosted", tag.get("content")))
    data = get_jobposting_jsonld(soup)
    if data:
        candidates.append(("json-ld datePosted", data.get("datePosted")))
    for tag in soup.select("[itemprop='datePosted']"):
        if tag.name != "meta":
            candidates.append(("itemprop datePosted", tag.get("content") or tag.get_text(strip=True)))
    return first_valid_date(candidates)


def is_recent(posted, days_back):
    """True if posted is within the last days_back days. No date -> KEEP_IF_NO_DATE."""
    if not days_back:
        return True
    iso = normalize_date(posted)
    if not iso:
        return KEEP_IF_NO_DATE
    return date.fromisoformat(iso) >= date.today() - timedelta(days=days_back)


# ----------------------------- country / city ---------------------------
def _wanted_countries():
    return {COUNTRY.lower()} | {str(c).lower() for c in COUNTRY_CODES}


def _location_tokens(text):
    return {t.strip().lower() for t in re.split(r"[,|/;()\-]+", text or "") if t.strip()}


def is_country(countries, location_text, scoped=False, use_text=True):
    """
    True if the job is in COUNTRY.
      countries  - country names/codes the site gave (best evidence)
      scoped     - the site's own search was already limited to COUNTRY, so a location
                   text without a country name ("Pune") is accepted
      use_text   - False = only trust the country codes (used when the location text may
                   not contain a country)
    Unknown location -> keep it (cannot tell).
    """
    wanted = _wanted_countries()
    codes = {str(c).strip().lower() for c in countries if c and str(c).strip()}
    if codes:
        return bool(codes & wanted)
    if not use_text or not (location_text or "").strip():
        return True
    if _location_tokens(location_text) & wanted or COUNTRY.lower() in location_text.lower():
        return True
    return scoped


def country_name(countries, location_text="", scoped=False):
    """Country to save: the site's own country if given, else found in the location, else ''."""
    wanted = _wanted_countries()
    for c in countries:
        c = str(c or "").strip()
        if c:
            return COUNTRY if c.lower() in wanted else c
    if _location_tokens(location_text) & wanted or COUNTRY.lower() in (location_text or "").lower():
        return COUNTRY
    return COUNTRY if scoped else ""


def matches_city(location_text):
    """True if the location is one of CITIES (or CITIES is switched off)."""
    if not CITIES:
        return True
    low = (location_text or "").lower()
    return any(w.lower() in low for words in CITIES.values() for w in words)


def experience_ok(min_experience):
    """True if the job's minimum experience is within MY_EXPERIENCE_YEARS."""
    if MY_EXPERIENCE_YEARS is None:
        return True
    value = str(min_experience or "").strip()
    if not value.isdigit():
        return KEEP_IF_NO_EXPERIENCE
    return int(value) <= MY_EXPERIENCE_YEARS


# ------------------------------- keywords -------------------------------
VOCAB = set()      # every word seen in job titles/skills (used for "did you mean")


def tokens(text):
    """'Senior Data Engineer - C++ / .NET' -> ['senior','data','engineer','c++','net']"""
    return [t.strip(".") for t in re.findall(r"[a-z0-9+#.]+", (text or "").lower()) if t.strip(".")]


def stem(word):
    """Very small stemmer so engineer / engineers / engineering all match each other."""
    w = word.lower()
    changed = True
    while changed and len(w) > 4:
        changed = False
        for suf in ("ing", "ers", "ed", "er", "es", "s"):
            if w.endswith(suf) and len(w) - len(suf) >= 4:
                w = w[:-len(suf)]
                changed = True
                break
    return w


def has_sequence(seq, sub):
    """True if the words in sub appear next to each other, in order, inside seq."""
    n = len(sub)
    return n > 0 and any(seq[i:i + n] == sub for i in range(len(seq) - n + 1))


def find_keyword(title="", skills="", description=""):
    """
    Return the first keyword found in the job text, or None if nothing matches.
    Whole words, any word ending ('engineer' also finds 'Engineers' / 'Engineering').
    No keywords at all -> everything matches (returns "").
    """
    if not KEYWORDS:
        return ""
    VOCAB.update(t for t in tokens(title + " " + skills) if len(t) >= 4)
    parts = [[stem(t) for t in tokens(x)] for x in (title, skills, description) if x]
    for kw in KEYWORDS:
        want = [stem(t) for t in tokens(kw)]
        if any(has_sequence(part, want) for part in parts):
            return kw
    return None


def is_excluded(title):
    """True if the job title contains one of EXCLUDE_KEYWORDS (same word matching as keywords)."""
    if not EXCLUDE_KEYWORDS:
        return False
    words = [stem(t) for t in tokens(title)]
    return any(has_sequence(words, [stem(t) for t in tokens(x)]) for x in EXCLUDE_KEYWORDS)


def suggest_keywords():
    """Correct typos in KEYWORDS using words seen in real job titles. Returns the new list."""
    vocab = sorted(VOCAB)
    known = {stem(v) for v in vocab}
    fixed_list = []
    for kw in KEYWORDS:
        fixed = []
        for w in kw.split():
            if w.lower() in VOCAB or stem(w) in known:
                fixed.append(w)
            else:
                close = difflib.get_close_matches(w.lower(), vocab, n=1, cutoff=0.75)
                fixed.append(close[0] if close else w)
        fixed_list.append(" ".join(fixed))
    return fixed_list


# ------------------------------- row building ---------------------------
def id_from_link(link):
    """Job id taken from a job URL (used only when the site gives no separate id)."""
    segs = [s for s in urlparse(link or "").path.split("/") if s]
    for s in reversed(segs):
        if s.isdigit() and len(s) >= 4:
            return s
    if "job" in segs and segs.index("job") + 1 < len(segs):
        return segs[segs.index("job") + 1]
    return segs[-1] if segs else ""


def make_row(source, job_id="", title="", location="", experience_text="", skills="",
             posted_date="", job_link="", description="", country=""):
    """Build one row in the common format. Min/Max experience are worked out here."""
    exp_min, exp_max = parse_experience(experience_text)
    if not exp_min:
        exp_min, exp_max = parse_experience(description)
    return {
        "source": source,
        "keyword": "",                 # filled in by Scraper.accept()
        "job_id": str(job_id or "") or id_from_link(job_link),
        "title": (title or "").strip(),
        "location": location or "",
        "country": country or "",
        "min_experience": exp_min,
        "max_experience": exp_max,
        "skills": skills or "",
        "posted_date": normalize_date(posted_date),     # always YYYY-MM-DD or empty
        "job_link": job_link or "",
        "description": description or "",
    }


def normalize_skills(value):
    """Normalize strings and structured API skill lists to a deduplicated comma-separated value."""
    items = []

    def add(item):
        if isinstance(item, dict):
            for key in ("Skill", "skill", "name", "Name", "value", "Value"):
                if item.get(key):
                    add(item[key])
                    return
        elif isinstance(item, set):
            for part in sorted(item, key=str.casefold):
                add(part)
        elif isinstance(item, (list, tuple)):
            for part in item:
                add(part)
        elif isinstance(item, str):
            text = clean_text(item)
            for part in re.split(r"[,;|\n•·●▪■◦]+", text):
                part = re.sub(
                    r"^(?:(?:technical|professional|key|required|preferred|soft)\s+)?skills?\s*:\s*",
                    "",
                    part,
                    flags=re.I,
                )
                part = part.strip(" \t\r\n•·●▪■◦-*–—:;,").rstrip(".")
                if part:
                    items.append(part)

    add(value)
    normalized, seen = [], set()
    for item in items:
        key = item.casefold()
        if key not in seen:
            seen.add(key)
            normalized.append(item)
    return ", ".join(normalized)


# --------------------------------- HTTP ---------------------------------
_local = threading.local()


def get_session():
    """One requests.Session per thread (safe to use from the worker threads)."""
    s = getattr(_local, "session", None)
    if s is None:
        s = requests.Session()
        s.headers.update({"User-Agent": USER_AGENT})
        _local.session = s
    return s


def http_get(url, params=None, headers=None, as_json=False, label=""):
    """
    GET with timeouts and retries (exponential back-off, honours Retry-After).
    Retries timeouts, connection errors, HTTP 429 and 5xx. Other 4xx errors fail at once.
    Returns text (or parsed JSON when as_json=True); raises HttpError when it cannot.
    """
    attempts = max(0, RETRIES) + 1
    last = ""
    for attempt in range(1, attempts + 1):
        retry_after = 0
        try:
            r = get_session().get(url, params=params, headers=headers, timeout=HTTP_TIMEOUT)
        except (requests.Timeout, requests.ConnectionError) as e:
            last = type(e).__name__
        except requests.RequestException as e:
            raise HttpError(f"{type(e).__name__}: {e}")
        else:
            code = r.status_code
            if code == 200:
                if not as_json:
                    return r.text
                try:
                    return r.json()
                except ValueError:
                    last = "answer was not valid JSON"
            elif code == 429 or code >= 500:
                last = f"HTTP {code}"
                wait_hint = r.headers.get("Retry-After", "")
                if wait_hint.isdigit():
                    retry_after = min(int(wait_hint), 60)
            else:
                raise HttpError(f"HTTP {code}: {r.text[:150]!r}")
        if attempt < attempts:
            wait = max(retry_after, min(2 ** attempt, 20)) + random.uniform(0, 0.5)
            print(f"  [retry {attempt}/{attempts - 1}] {label or url[:70]}: {last}; waiting {wait:.1f}s")
            time.sleep(wait)
    raise HttpError(f"{last} after {attempts} attempts")


def parallel(func, items, workers=None):
    """
    Run func(item) for every item with a few threads at once.
    Yields (item, result, error) in the ORIGINAL order, so the caller (main thread)
    can save rows one by one. Works in small batches so progress appears steadily.
    """
    items = list(items)
    workers = max(1, int(workers or WORKERS or 1))
    if workers == 1 or len(items) <= 1:
        for it in items:
            try:
                yield it, func(it), None
            except Exception as e:
                yield it, None, e
        return
    batch = workers * 4
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for i in range(0, len(items), batch):
            chunk = items[i:i + batch]
            futures = [pool.submit(func, it) for it in chunk]
            for it, fut in zip(chunk, futures):
                try:
                    yield it, fut.result(), None
                except Exception as e:
                    yield it, None, e


_RAW_SAVED = set()


def save_raw(company, kind, payload):
    """DEBUG_SAVE_RAW: keep the first raw answer of each kind so field names can be checked."""
    if not DEBUG_SAVE_RAW or (company, kind) in _RAW_SAVED:
        return
    _RAW_SAVED.add((company, kind))
    try:
        folder = out_path(DEBUG_DIR)
        os.makedirs(folder, exist_ok=True)
        ext = "json" if not isinstance(payload, str) else "html"
        path = os.path.join(folder, f"{company}_{kind}.{ext}")
        with open(path, "w", encoding="utf-8") as f:
            if isinstance(payload, str):
                f.write(payload)
            else:
                json.dump(payload, f, indent=2, ensure_ascii=False, default=str)
        print(f"  [debug] saved raw {kind} sample -> {path}")
    except Exception as e:
        print(f"  [debug] could not save raw sample: {e}")


# -------------------------------- browser -------------------------------
@contextmanager
def browser_page(headless=HEADLESS, timeout=None, block_heavy=False):
    """Open Chromium, give back (context, page), always close it afterwards."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        ctx = browser.new_context(user_agent=USER_AGENT, locale="en-US",
                                  viewport={"width": 1400, "height": 900})
        if timeout:
            ctx.set_default_timeout(timeout)
        if block_heavy:        # images / fonts / video are never needed for the data
            ctx.route("**/*", lambda route: route.abort()
                      if route.request.resource_type in ("image", "media", "font")
                      else route.continue_())
        page = ctx.new_page()
        try:
            yield ctx, page
        finally:
            browser.close()


def settle(page, timeout=8000):
    """Wait for the network to calm down; busy sites may never do, so ignore timeout."""
    try:
        page.wait_for_load_state("networkidle", timeout=timeout)
    except Exception:
        pass


def safe_goto(page, url, idle=True):
    """Open a URL with retries and exponential backoff. idle=False skips the slow network wait."""
    for attempt in range(1, RETRIES + 1):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=PAGE_LOAD_TIMEOUT_MS)
            if idle:
                settle(page, 15000)
            return True
        except Exception as e:
            print(f"  [retry {attempt}/{RETRIES}] {url} -> {str(e)[:100]}")
            time.sleep(2 ** attempt)
    return False


def dismiss_cookie_banner(page):
    """Close the cookie popup so it cannot block clicks or hide content."""
    for sel in ["#onetrust-accept-btn-handler",
                "section[ph-module='gdpr'] button.phw-s-accept-btn",
                "section[ph-module='gdpr'] button[data-ph-at-id*='accept' i]"]:
        try:
            btn = page.locator(sel).first
            if btn.is_visible():
                btn.click(timeout=1000)
                page.wait_for_timeout(250)
                return
        except Exception:
            continue
    try:
        btn = page.locator("section[ph-module='gdpr']").get_by_role(
            "button", name=re.compile(r"accept|agree|allow", re.I)).first
        if btn.is_visible():
            btn.click(timeout=1000)
            page.wait_for_timeout(250)
            return
    except Exception:
        pass
    # last resort: hide the popup with CSS
    try:
        page.add_style_tag(content="section[ph-module='gdpr'], #onetrust-consent-sdk "
                                 "{display:none !important;}")
    except Exception:
        pass


def get_jobposting_jsonld(soup):
    """Find the schema.org JobPosting block, if the page has one."""
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            blob = json.loads(tag.string or tag.get_text() or "")
        except json.JSONDecodeError:
            continue
        candidates = blob if isinstance(blob, list) else [blob]
        for item in list(candidates):
            if isinstance(item, dict) and isinstance(item.get("@graph"), list):
                candidates.extend(item["@graph"])
        for item in candidates:
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                return item
    return {}


def jsonld_location(data):
    """JobPosting JSON-LD -> (location_text, [countries])."""
    locs = data.get("jobLocation") or []
    locs = locs if isinstance(locs, list) else [locs]
    places, countries = [], []
    for loc in locs:
        addr = (loc or {}).get("address", {}) or {}
        parts = [addr.get("addressLocality"), addr.get("addressRegion"), addr.get("addressCountry")]
        parts = [p.get("name") if isinstance(p, dict) else p for p in parts]
        places.append(", ".join(str(p) for p in parts if p))
        c = addr.get("addressCountry")
        countries.append(c.get("name") if isinstance(c, dict) else c)
    return " | ".join(p for p in places if p), countries


# ================================ 3. STORE ===============================
# Old CSVs (from the separate scripts) used different column names. They are
# renamed on load so you can keep resuming from them.
LEGACY_COLUMNS = {
    "Job ID": "job_id", "Job Title": "title", "Location": "location",
    "Min Experience": "min_experience", "Max Experience": "max_experience",
    "Job Link": "job_link", "Posted Date": "posted_date", "Job Description": "description",
    "Skills": "skills", "id": "job_id",
    "description_stripped": "description", "update_date": "posted_date",
    "apply_job_link": "job_link", "apply_link": "job_link", "summary": "description",
    "experience": "experience_text",
}


def dedupe(df, key):
    """
    Drop duplicate jobs (newest wins). The job is identified by `key`; a row with a blank
    key falls back to its job_link. Rows with no identifier at all are kept, never merged.
    """
    if df.empty:
        return df
    k = df[key].astype(str).str.strip()
    k = k.where(k != "", df["job_link"].astype(str).str.strip())
    dup = (k != "") & k.duplicated(keep="last")
    return df[~dup]


class Store:
    """
    One shared CSV (all_jobs.csv) for every site.
    A Store only touches the rows whose "source" is its own site, so running
    one company never deletes the saved rows of the other companies.
    Rows are appended as they are scraped, so a crash loses nothing, and the
    whole file is rewritten atomically (temp file + rename), never half-written.
    """

    def __init__(self, scraper):
        self.scraper = scraper
        self.path = out_path(MERGED_CSV)

    def _load_all(self):
        """The whole all_jobs.csv (every company) in the common column format."""
        if not os.path.exists(self.path):
            return pd.DataFrame(columns=COLUMNS)
        df = pd.read_csv(self.path, dtype=str, encoding="utf-8-sig").fillna("")
        df = df.rename(columns=LEGACY_COLUMNS)
        df = df.loc[:, ~df.columns.duplicated()]
        if "experience_text" in df.columns and "min_experience" not in df.columns:
            parsed = df["experience_text"].apply(parse_experience)     # very old files
            df["min_experience"] = [p[0] for p in parsed]
            df["max_experience"] = [p[1] for p in parsed]
        for col in COLUMNS:
            if col not in df.columns:
                df[col] = ""
        return df[COLUMNS]

    def _read(self):
        """Only the rows of this site."""
        df = self._load_all()
        df = df[df["source"] == self.scraper.name].copy()
        # rows with no min/max experience: work them out from the description
        blank = df["min_experience"].astype(str).str.strip() == ""
        if blank.any():
            parsed = df.loc[blank, "description"].apply(parse_experience)
            df.loc[blank, "min_experience"] = [p[0] for p in parsed]
            df.loc[blank, "max_experience"] = [p[1] for p in parsed]
        return df[COLUMNS]

    def _write(self, df):
        """Replace this site's rows in all_jobs.csv; every other site's rows stay as they are."""
        others = self._load_all()
        others = others[others["source"] != self.scraper.name]
        frames = [f for f in (others, df) if not f.empty]
        combined = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=COLUMNS)
        tmp = self.path + ".tmp"
        try:
            combined[COLUMNS].to_csv(tmp, index=False, encoding="utf-8-sig")
            os.replace(tmp, self.path)
        except PermissionError:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise PermissionError(f"Close {self.path} in Excel first, then run again.")

    def prepare(self):
        """Load this site's saved rows, upgrade them to the common format, drop duplicates."""
        df = self._read()
        df["description"] = df["description"].apply(clean_text)
        fixed = df["posted_date"].apply(lambda v: normalize_date(v) or v)     # one date format
        changed = int((fixed != df["posted_date"]).sum())
        if changed:
            print(f"  {changed} saved posted dates were converted to YYYY-MM-DD")
        df["posted_date"] = fixed
        df = dedupe(df, self.scraper.key)
        self._write(df)
        return df

    def done_keys(self):
        """Keys of jobs that are fully saved. Incomplete rows are scraped again."""
        df = self._read()
        return {r[self.scraper.key] for r in df.to_dict("records")
                if r[self.scraper.key] and self.scraper.is_complete(r)}

    def append(self, row):
        pd.DataFrame([row], columns=COLUMNS).to_csv(
            self.path, mode="a", index=False,
            header=not os.path.exists(self.path), encoding="utf-8-sig")

    def finalize(self):
        """Newest row wins if a job was scraped twice (e.g. a re-scrape)."""
        before = self._read()
        df = dedupe(before, self.scraper.key)
        self._write(df)
        return df, len(before) - len(df)


# ========================== 4. SCRAPER CLASSES ===========================
class Scraper:
    """Base class. A scraper only has to implement run(done, emit)."""
    name = ""             # used for the source column (and to pick this site's rows in the CSV)
    key = "job_id"        # column that uniquely identifies a job (for resume / dedupe)
    days_back = None      # date filter (set from config.DAYS_BACK in run_one)
    headless = HEADLESS
    server_search = True  # True = the site can search by keyword itself (run once per keyword)
    country_scoped = False  # True = the site's own search is already limited to COUNTRY

    # ---- statistics shown in the log and in the final summary ----
    def reset_stats(self):
        self.counts = Counter()          # pages, found, duplicates, errors ...
        self.rejected = Counter()        # why jobs were dropped
        self.date_sources = Counter()    # where posted dates came from
        self.date_missing = Counter()    # why a posted date is empty
        self.warnings = Counter()        # rows saved with a missing field
        self.error_log = []
        self._date_warned = 0

    def _ensure_stats(self):
        if not hasattr(self, "counts"):
            self.reset_stats()

    def count(self, what, n=1):
        self._ensure_stats()
        self.counts[what] += n

    def bump(self, reason):
        """Count a rejected job (printed as one summary line, not one line per job)."""
        self._ensure_stats()
        self.rejected[reason] += 1

    def error(self, message):
        """Remember and print an API / scraping error."""
        self._ensure_stats()
        self.counts["errors"] += 1
        self.error_log.append(message)
        print(f"  [error] {message}")

    def note_date(self, job_id, posted, source="", reason=""):
        """Record whether a posted date was found, and why not when it is empty."""
        self._ensure_stats()
        if posted:
            self.date_sources[source or "unknown"] += 1
            return
        self.date_missing[reason or "not given by the site"] += 1
        if self._date_warned < 5:
            self._date_warned += 1
            print(f"  [date] job {job_id}: posted date left EMPTY - {reason or 'not given by the site'}")
        elif self._date_warned == 5:
            self._date_warned += 1
            print("  [date] (further missing dates are counted, not printed one by one)")

    def validate(self, row):
        """Count important fields that are empty (the job is still kept, nothing is invented)."""
        self._ensure_stats()
        for field in ("job_id", "title", "location", "job_link", "description"):
            if not str(row.get(field) or "").strip():
                self.warnings[f"no {field}"] += 1

    # ---- to be provided by each site ----
    def run(self, done, emit, keyword=None):
        raise NotImplementedError

    def is_complete(self, row):
        """Is this saved row good enough to skip next time?"""
        if not row.get("description"):
            return False
        return bool(row.get("posted_date")) or not RESCRAPE_MISSING_DATES

    # ---- filters, same for every site ----
    def accept_basic(self, row):
        """Keyword, exclude, city and experience filters (nothing that needs the posted date)."""
        hit = find_keyword(row["title"], row["skills"],
                           row["description"] if MATCH_DESCRIPTION else "")
        if hit is None:
            self.bump("no keyword match")
            return False
        if is_excluded(row["title"]):
            self.bump("excluded keyword in title")
            return False
        row["keyword"] = hit
        if not matches_city(row["location"]):
            self.bump("other city")
            return False
        if not experience_ok(row["min_experience"]):
            self.bump("needs more experience")
            return False
        return True

    def accept_date(self, row):
        """Date filter. An empty date is kept only when KEEP_IF_NO_DATE is True."""
        if not self.days_back:
            return True
        if not row["posted_date"]:
            if KEEP_IF_NO_DATE:
                return True
            self.bump("no posted date")
            return False
        if not is_recent(row["posted_date"], self.days_back):
            self.bump(f"older than {self.days_back} days")
            return False
        return True

    def accept(self, row):
        return self.accept_basic(row) and self.accept_date(row)


# ------------------------------- Capgemini ------------------------------
class CapgeminiScraper(Scraper):
    name = "capgemini"
    key = "job_id"
    country_scoped = True        # the API is asked for one country_code
    SKILL_PATTERNS = (
        (r"\bAzure AI Foundry\b", "Azure AI Foundry"),
        (r"\bAzure AI Search\b", "Azure AI Search"),
        (r"\bAzure Functions\b", "Azure Functions"),
        (r"\bAzure DevOps\b", "Azure DevOps"),
        (r"\bAzure App Service\b|\bApp Service\b", "Azure App Service"),
        (r"\bAzure Agent Service\b", "Azure Agent Service"),
        (r"\b(?:Azure )?Key Vault\b", "Azure Key Vault"),
        (r"\bAKS\b", "AKS"),
        (r"\bMicrosoft Agent Framework\b", "Microsoft Agent Framework"),
        (r"\bFastAPI\b", "FastAPI"),
        (r"\bDjango\b", "Django"),
        (r"\bPostgreSQL\b", "PostgreSQL"),
        (r"\bAmazon RDS\b", "Amazon RDS"),
        (r"\bCosmos DB\b", "Cosmos DB"),
        (r"\bpgvector\b", "pgvector"),
        (r"\bRedis\b", "Redis"),
        (r"\bJira\b", "Jira"),
        (r"\bConfluence\b", "Confluence"),
        (r"\bPostman\b", "Postman"),
        (r"\bSwagger\b|\bOpenAPI\b", "Swagger/OpenAPI"),
        (r"\bqTest\b", "qTest"),
        (r"\bTOSCA\b", "TOSCA"),
        (r"\bAPI testing\b", "API testing"),
        (r"\bmicroservices testing\b", "Microservices testing"),
        (r"\bintegration testing\b", "Integration testing"),
        (r"\bquality assurance\b", "Quality assurance"),
        (r"\bdefect lifecycle management\b", "Defect lifecycle management"),
        (r"\btest design techniques\b", "Test design"),
        (r"\bETL testing\b", "ETL testing"),
        (r"\bbig data testing\b", "Big data testing"),
        (r"\bGenRocket\b", "GenRocket"),
        (r"\bAgentic AI\b", "Agentic AI"),
        (r"\bPrompt engineering\b", "Prompt engineering"),
        (r"\btool calling\b", "Tool calling"),
        (r"\bAI guardrails\b", "AI guardrails"),
        (r"\bmodel evaluation\b", "Model evaluation"),
        (r"\basynchronous programming\b", "Asynchronous programming"),
        (r"\bmanaged identities\b", "Managed identities"),
        (r"\btechnical estimation\b", "Technical estimation"),
        (r"\brisk management\b", "Risk management"),
        (r"\bresiliency\b", "Resiliency"),
        (r"\bscalability\b", "Scalability"),
        (r"\bobservability\b", "Observability"),
        (r"\bstate management\b", "State management"),
        (r"\bcontext management\b", "Context management"),
        (r"\bhuman review\b", "Human review"),
        (r"\bcheckpointing\b", "Checkpointing"),
        (r"\bwindowing and watermarking\b", "Windowing and watermarking"),
        (r"\btransformWithState\b", "transformWithState"),
        (r"\bvector retrieval\b", "Vector retrieval"),
        (r"\bmulti[- ]agent orchestration\b", "Multi-agent orchestration"),
        (r"\bAzure OpenAI\b", "Azure OpenAI"),
        (r"\bSpark Structured Streaming\b", "Spark Structured Streaming"),
        (r"\bstreaming pipelines?\b", "Streaming pipelines"),
        (r"\bEvent Hubs\b", "Event Hubs"),
        (r"\bKinesis\b", "Kinesis"),
        (r"\bGreat Expectations\b", "Great Expectations"),
        (r"\bDeequ\b", "Deequ"),
        (r"\bschema registry\b", "Schema Registry"),
        (r"\bAvro\b", "Avro"),
        (r"\bProtobuf\b", "Protobuf"),
        (r"\bdata reconciliation\b", "Data reconciliation"),
        (r"\bdata quality\b", "Data quality"),
        (r"\bmedallion architecture\b", "Medallion architecture"),
        (r"\bdata vault modeling\b", "Data vault modeling"),
        (r"\bstar schema\b", "Star schema"),
        (r"\bsnowflake schema\b", "Snowflake schema"),
        (r"\bErwin Data Modeler\b", "Erwin Data Modeler"),
        (r"\bdata warehousing\b", "Data warehousing"),
        (r"\bmetadata management\b", "Metadata management"),
        (r"\bdata lineage\b", "Data lineage"),
        (r"\bfinancial services\b", "Financial services"),
        (r"\binsurance domain\b", "Insurance domain"),
        (r"\bcloud migration\b", "Cloud migration"),
        (r"\bML[- ](?:pipelines?|models?|frameworks?|infrastructure|workflows?|testing|validation)\b",
         "Machine learning"),
        (r"\bTensorFlow Serving\b", "TensorFlow Serving"),
        (r"\bTorchServe\b", "TorchServe"),
        (r"\bGitLab\b", "GitLab"),
        (r"\bArtifactory\b", "Artifactory"),
        (r"\bGitflow\b", "Gitflow"),
        (r"\bPrometheus\b", "Prometheus"),
        (r"\bGrafana\b", "Grafana"),
        (r"\bELK stack\b", "ELK stack"),
        (r"\bembedded systems?\b", "Embedded systems"),
        (r"\bembedded (?:software|firmware)\b", "Embedded software"),
        (r"\bfirmware\b", "Firmware"),
        (r"\bdevice drivers?\b", "Device drivers"),
        (r"\bhardware abstraction layers?\b|\bHAL\b", "Hardware abstraction layer"),
        (r"\bFreeRTOS\b", "FreeRTOS"),
        (r"\bRTOS\b", "RTOS"),
        (r"\bAUTOSAR\b", "AUTOSAR"),
        (r"\bQNX\b", "QNX"),
        (r"\bVxWorks\b", "VxWorks"),
        (r"(?<!\w)C\+\+(?!\w)", "C++"),
        (r"(?<!\w)C#(?!\w)", "C#"),
        (r"\bC programming\b|\bC language\b", "C"),
        (r"\bDatabricks\b", "Databricks"),
        (r"\bLangGraph\b", "LangGraph"),
        (r"\bLlamaIndex\b", "LlamaIndex"),
        (r"\bMCP\b", "MCP"),
        (r"\bOpenAI\b", "OpenAI"),
        (r"\bAmazon Bedrock\b|\bBedrock\b", "Amazon Bedrock"),
        (r"\bLLMs?\b", "Large language models"),
        (r"\bVLMs?\b", "Vision language models"),
        (r"\bSLMs?\b", "Small language models"),
        (r"\bRAG\b", "RAG"),
        (r"\bCAG\b", "CAG"),
        (r"\bknowledge graph\b", "Knowledge graphs"),
        (r"\bembeddings?\b", "Embeddings"),
        (r"\bvector search\b", "Vector search"),
        (r"\bMLOps\b", "MLOps"),
        (r"\bmodel lifecycle management\b", "Model lifecycle management"),
        (r"\bAI\s*/?\s*ML\b", "AI/ML"),
        (r"\bNLP\b|\bnatural language processing\b", "NLP"),
        (r"\bLangChain\b", "LangChain"),
        (r"\bAWS Textract\b", "AWS Textract"),
        (r"\bAWS Comprehend\b", "AWS Comprehend"),
        (r"\bAWS Redshift\b|\bAmazon Redshift\b|\bRedshift\b", "Amazon Redshift"),
        (r"\bSAP S/?4HANA\b", "SAP S/4HANA"),
        (r"\bSAP ECC\b", "SAP ECC"),
        (r"\bABAP CDS\b", "ABAP CDS"),
        (r"\bGuidewire Policy ?Center\b", "Guidewire PolicyCenter"),
        (r"\bpolicy administration\b", "Policy administration"),
        (r"\bcommercial property and casualty\b|\bP&C insurance\b", "Property and casualty insurance"),
        (r"\buser stories\b", "User stories"),
        (r"\bbusiness process diagrams?\b", "Business process diagrams"),
        (r"\bSDLC\b", "SDLC"),
        (r"\bPMLC\b", "PMLC"),
        (r"\bASP\.NET Core\b", "ASP.NET Core"),
        (r"(?<!\w)\.NET(?:\s+\d+(?:\.\d+)*)?(?!\w)", ".NET"),
        (r"\bEntity Framework Core\b", "Entity Framework Core"),
        (r"\bReact(?:\.js)?\b", "React"),
        (r"\bTypeScript\b", "TypeScript"),
        (r"\bJavaScript\b", "JavaScript"),
        (r"\bHTML5\b", "HTML5"),
        (r"\bSQL Server\b", "SQL Server"),
        (r"\bRESTful APIs?\b", "REST APIs"),
        (r"\bSOLID principles\b", "SOLID principles"),
        (r"\bauthentication\b", "Authentication"),
        (r"\bauthorization\b", "Authorization"),
        (r"\bperformance optimization\b", "Performance optimization"),
        (r"\bazure data factory\b", "Azure Data Factory"),
        (r"\bazure databricks\b", "Azure Databricks"),
        (r"\bazure data lake\b", "Azure Data Lake"),
        (r"\bazure synapse\b", "Azure Synapse"),
        (r"\bmicrosoft fabric\b", "Microsoft Fabric"),
        (r"\bazure event hubs?\b", "Azure Event Hubs"),
        (r"\bazure digital twins?\b", "Azure Digital Twins"),
        (r"\baws iot twinmaker\b", "AWS IoT TwinMaker"),
        (r"\bsiemens teamcenter\b", "Siemens Teamcenter"),
        (r"\bapache spark streaming\b", "Apache Spark Streaming"),
        (r"\bapache kafka\b", "Apache Kafka"),
        (r"\baws glue\b", "AWS Glue"),
        (r"\bgoogle bigquery\b|\bbigquery\b", "BigQuery"),
        (r"\bdataflow\b", "Dataflow"),
        (r"\bdataproc\b", "Dataproc"),
        (r"\bpower bi\b", "Power BI"),
        (r"\bpower query\b", "Power Query"),
        (r"\btime[- ]series databases?\b", "Time-series databases"),
        (r"\bgraph databases?\b", "Graph databases"),
        (r"\bautomated testing\b", "Automated testing"),
        (r"\bdata pipeline orchestration\b", "Data pipeline orchestration"),
        (r"\bdata governance\b", "Data governance"),
        (r"\bpredictive maintenance\b", "Predictive maintenance"),
        (r"\bindustrial analytics\b", "Industrial analytics"),
        (r"\bproblem[- ]solving\b", "Problem solving"),
        (r"\bstakeholder management\b", "Stakeholder management"),
        (r"\bcustomer orientation\b", "Customer orientation"),
        (r"\bteam building\b", "Team building"),
        (r"\bcommunication\b", "Communication"),
        (r"\bpresentation\b", "Presentation"),
        (r"\bcollaboration\b", "Collaboration"),
        (r"\bleadership\b", "Leadership"),
        (r"\banalytical skills\b", "Analytical skills"),
        (r"\bdecision making\b", "Decision making"),
        (r"\bpython\b", "Python"),
        (r"\bpyspark\b", "PySpark"),
        (r"\bsql\b", "SQL"),
        (r"\bjava\b", "Java"),
        (r"\bscala\b", "Scala"),
        (r"\betl\s*/\s*elt\b", "ETL/ELT"),
        (r"\bapache spark\b|\bspark streaming\b", "Apache Spark"),
        (r"\bmqtt\b", "MQTT"),
        (r"\bkafka\b", "Kafka"),
        (r"\bairflow\b", "Airflow"),
        (r"\bcomposer\b", "Composer"),
        (r"\bdbt\b", "dbt"),
        (r"\bdax\b", "DAX"),
        (r"\bdocker\b", "Docker"),
        (r"\bkubernetes\b", "Kubernetes"),
        (r"\bgit\b", "Git"),
        (r"\bci\s*[-/]?\s*cd\b", "CI/CD"),
        (r"\baws\b", "AWS"),
        (r"\bgcp\b", "GCP"),
        (r"\biot\b", "IoT"),
        (r"\bdigital twin\b", "Digital Twin"),
        (r"\bai\s*/\s*ml\b", "AI/ML"),
        (r"\bmachine learning\b", "Machine learning"),
        (r"\bgenerative ai\b", "Generative AI"),
        (r"\bdata modeling\b", "Data modeling"),
        (r"\bdata integration\b", "Data integration"),
        (r"\bdata pipelines?\b", "Data pipelines"),
        (r"\bdata lakes?\b", "Data lakes"),
        (r"\bdata warehouses?\b", "Data warehouses"),
        (r"\bcloud\b", "Cloud"),
    )

    def __init__(self, cfg=CAPGEMINI):
        self.cfg = cfg
        self.keyword = None
        self.server_search = cfg.get("server_keyword_search", True)
        self.headers = {"Accept": "application/json"}

    @classmethod
    def extract_skills(cls, job, description):
        explicit = normalize_skills(job.get("skills"))
        skill_text = clean_text(description)
        role_start = re.search(
            r"\b(?:your role|your profile|primary skills?|technical skills|"
            r"key responsibilities|job description)\b",
            skill_text,
            re.I,
        )
        if role_start:
            skill_text = skill_text[role_start.start():]
        skill_text = re.split(
            r"\b(?:what you['’]ll love about working here|about capgemini|"
            r"capgemini is a global business)\b",
            skill_text,
            maxsplit=1,
            flags=re.I,
        )[0]
        matches = []
        for pattern, skill in cls.SKILL_PATTERNS:
            for match in re.finditer(pattern, skill_text, re.I):
                matches.append((match.start(), -(match.end() - match.start()),
                                match.end(), skill))
        matches.sort()
        found, spans = [], []
        for start, _, end, skill in matches:
            if skill in found or any(start < stop and end > begin for begin, stop in spans):
                continue
            found.append(skill)
            spans.append((start, end))
        return normalize_skills([explicit, found])

    @staticmethod
    def format_posted_date(value):
        """Any date text -> YYYY-MM-DD ('' if unreadable). Kept for compatibility."""
        return normalize_date(value)

    def is_complete(self, row):
        description = row.get("description") or ""
        expected_skills = self.extract_skills({}, description)
        expected_min, expected_max = parse_experience(description)
        date_ok = bool(row.get("posted_date")) or not RESCRAPE_MISSING_DATES
        return bool(
            description
            and row.get("job_link")
            and date_ok
            and row.get("skills", "") == expected_skills
            and row.get("min_experience", "") == expected_min
            and row.get("max_experience", "") == expected_max
        )

    @staticmethod
    def pick(job, words, exclude=()):
        """First non-empty value whose key name contains one of the words."""
        for k, v in job.items():
            kl = k.lower()
            if any(w in kl for w in words) and not any(x in kl for x in exclude) and v:
                return v
        return None

    @staticmethod
    def listing_id(job):
        if not isinstance(job, dict):
            return ""
        return str(job.get("id") or job.get("ref") or job.get("_id") or "")

    # ---- posted date: API field -> official job page -> (optional) fallback fields ----
    def page_allowed(self, link):
        """Only open job pages on the official Capgemini sites (config: page_hosts)."""
        p = urlparse(link)
        host = (p.hostname or "").lower()
        hosts = self.cfg.get("page_hosts") or ["capgemini.com"]
        host_ok = any(host == h or host.endswith("." + h) for h in hosts)
        return host_ok and (p.scheme == "https" or host in ("127.0.0.1", "localhost"))

    def page_posted_date(self, row):
        """-> (date, source, reason). Reads datePosted from the job's own page."""
        link, job_id = row["job_link"], row["job_id"]
        if not link:
            return "", "", "the API record has no job link to read the date from"
        if not self.page_allowed(link):
            return "", "", f"job link is not on an allowed Capgemini site ({urlparse(link).hostname})"
        text, reason = None, ""
        try:
            text = http_get(link, headers={"Accept": "text/html"}, label=f"Capgemini job page {job_id}")
        except HttpError as e:
            reason = f"job page could not be loaded ({e})"
        time.sleep(self.cfg.get("detail_delay", 0.3))
        if text is None:
            return "", "", reason
        save_raw("capgemini", "job_page", text)
        iso, source, problems = html_posted_date(BeautifulSoup(text, "html.parser"))
        if iso:
            return iso, f"job page ({source})", ""
        return "", "", "job page has no readable datePosted" + (f" [{'; '.join(problems)}]" if problems else "")

    def resolve_date(self, item):
        """item = (row, api_record) -> (date, source, reason). Runs in a worker thread."""
        row, job = item
        iso, label, problems = first_valid_date(
            [(f"API {k}", job.get(k)) for k in self.cfg.get("api_date_fields", ())])
        if iso:
            return iso, label, ""
        iso, source, reason = self.page_posted_date(row)
        if iso:
            return iso, source, ""
        iso, label, _ = first_valid_date(
            [(f"API {k} (fallback, not the original posted date)", job.get(k))
             for k in self.cfg.get("fallback_date_fields", ())])
        if iso:
            return iso, label, ""
        return "", "", reason

    # ---- API ----
    def fetch_page(self, page, country_code=None):
        params = {"page": page, "size": self.cfg["page_size"]}
        if self.keyword:
            params[self.cfg["search_param"]] = self.keyword
        code = country_code or self.cfg["country_code"]
        if code:
            params["country_code"] = code
        context = f"Capgemini keyword='{self.keyword or 'all'}' page={page}"
        try:
            payload = http_get(self.cfg["api_url"], params=params, headers=self.headers,
                               as_json=True, label=context)
        except HttpError as e:
            self.error(f"{context}: {e}")
            return None
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            shape = sorted(payload)[:8] if isinstance(payload, dict) else type(payload).__name__
            self.error(f"{context}: unexpected API response shape ({shape})")
            return None
        save_raw("capgemini", "api_page", {**payload, "data": payload["data"][:3]})
        print(f"  {context}: {len(payload['data'])} records (API total={payload.get('count')})")
        return payload

    def to_row(self, job):
        if not isinstance(job, dict):
            return None
        job_id = self.listing_id(job)
        if not job_id or not job.get("title"):
            self.error(f"Capgemini API record missing an id or title: {sorted(job.keys())[:12]}")
            return None
        description = clean_text(job.get("description") or job.get("description_stripped") or "")
        location = job.get("location") or ""
        return make_row(
            self.name,
            job_id=job_id,
            title=job["title"],
            location=location,
            experience_text=description,
            skills=self.extract_skills(job, description),
            job_link=job.get("apply_job_url") or "",
            description=description,
            country=country_name([self.pick(job, ["country"], exclude=("code",))], location,
                                 self.country_scoped),
        )

    def process_jobs(self, jobs, done, emit):
        """Cheap filters first, then the posted dates (several job pages at once), then save."""
        pending = []
        for job in jobs:
            job_id = self.listing_id(job)
            if job_id and job_id in done:
                self.count("duplicates")
                continue
            row = self.to_row(job)
            if row is None:
                self.bump("record without id/title")
                continue
            if not self.accept_basic(row):
                continue
            self.validate(row)
            pending.append((row, job))
        for (row, job), result, err in parallel(self.resolve_date, pending):
            iso, source, reason = result if err is None else ("", "", f"date lookup failed ({err})")
            row["posted_date"] = iso
            self.note_date(row["job_id"], iso, source, reason)
            if not self.accept_date(row):
                continue
            emit(row)
            print(f"  + {row['job_id']} - {row['title']} | {row['location']} | "
                  f"{row['posted_date'] or 'no date'}")

    def run(self, done, emit, keyword=None):
        self.keyword = keyword
        max_pages = self.cfg.get("max_pages")
        codes = list(dict.fromkeys(
            code for code in [self.cfg.get("country_code"), *(self.cfg.get("fallback_codes") or [])]
            if code
        ))
        if not codes:
            raise ValueError("Capgemini requires a country_code or at least one fallback code.")
        context = f"Capgemini keyword='{self.keyword or 'all'}'"
        page, total, scanned, failed_in_row = 1, None, 0, 0
        active_code, seen_ids = None, set()
        while True:
            payload = None
            if page == 1:
                for code in codes:
                    payload = self.fetch_page(page, code)
                    if payload is None:
                        print(f"  {context}: failed for country_code={code}; trying the next code.")
                        continue
                    if payload.get("data"):
                        active_code = code
                        break
                    print(f"  {context}: no jobs for country_code={code}; trying the next code.")
            else:
                payload = self.fetch_page(page, active_code)
            if payload is None:
                failed_in_row += 1
                if total is None or failed_in_row >= 3:
                    self.error(f"{context}: stopped at page {page} after repeated failures; "
                               "saved jobs are kept and the rest can be fetched on the next run")
                    break
                print(f"  {context}: page {page} failed after retries; continuing with page {page + 1}")
                page += 1
                continue
            failed_in_row = 0
            jobs = payload.get("data") or []
            if not jobs:
                if page == 1:
                    print(f"  {context}: the API returned no jobs.")
                break
            if total is None and payload.get("count") is not None:
                try:
                    total = int(payload["count"])
                except (TypeError, ValueError):
                    total = None
            ids = {self.listing_id(j) for j in jobs} - {""}
            if page > 1 and ids and ids <= seen_ids:
                print(f"  {context}: page {page} repeats earlier records - the API is not paging; stopping.")
                break
            seen_ids |= ids
            self.count("pages")
            self.count("found", len(jobs))
            self.process_jobs(jobs, done, emit)
            scanned += len(jobs)               # real number received (the API may cap `size`)
            print(f"  {context}: page {page} done, {scanned}"
                  f"{f' / {total}' if total else ''} API jobs scanned")
            if total is not None and scanned >= total:
                break
            if max_pages and page >= max_pages:
                print(f"  Reached max_pages ({max_pages}).")
                break
            page += 1
            time.sleep(self.cfg.get("detail_delay", 0.3))


def extract_skills_from_description(description):
    text = clean_text(description)
    if re.match(r"\s*The Opportunity\b", text, re.I):
        role_intro = re.search(r"\bAs\s+(?:a|an)\b", text, re.I)
        if role_intro:
            text = text[role_intro.start():]
    return CapgeminiScraper.extract_skills({}, text)


def normalize_skill_section(value):
    canonical = extract_skills_from_description(value)
    canonical_terms = canonical.split(", ") if canonical else []
    normalized = normalize_skills(value)
    concise = []
    ignored_exact = {
        "aggregates", "computer science", "expectations", "information systems",
        "information technology", "key-level comparisons", "row counts",
    }
    ignored_lead = re.compile(
        r"^(?:and\b|or\b|including\b|mandatory\b|at least\b|a minimum\b|ability\b|candidate\b|"
        r"demonstrated\b|excellent\b|experience\b|exposure\b|familiarity\b|"
        r"good\b|hands[- ]on\b|knowledge\b|must\b|preferred\b|proficiency\b|"
        r"required\b|should\b|strong\b|understanding\b|working knowledge\b|"
        r"bachelor'?s?\s+degree\b|master'?s?\s+degree\b|"
        r"\d+\s*(?:to|-)\s*\d+\s+years?\b)",
        re.I,
    )
    for item in normalized.split(", "):
        item = re.sub(
            r"\s*(?:\((?:mandatory|optional|preferred|required)\)|"
            r"(?:(?:is\s+)?(?:mandatory|optional|preferred|required|desirable)))\s*$",
            "",
            item,
            flags=re.I,
        )
        if item.casefold() in ignored_exact or ignored_lead.search(item):
            continue
        item_key = re.sub(r"[^a-z0-9]+", "", item.casefold())
        aliases = {
            re.sub(r"[^a-z0-9]+", "", alias.casefold())
            for term in canonical_terms for alias in (term, *term.split("/"))
        }
        if item_key in aliases or any(
            len(item.split()) <= 2 and term.casefold().endswith(f" {item.casefold()}")
            for term in canonical_terms
        ):
            continue
        if any(re.search(rf"\b{re.escape(term)}\b", item, re.I) for term in canonical_terms):
            continue
        if len(item.split()) > 5:
            continue
        if len(item.split()) > 2 and re.search(r"\b(?:and|or|with|for|including|such as)\b", item, re.I):
            continue
        concise.append(item)
    return normalize_skills([canonical, concise])


# ----------------- Oracle HCM sites (Hexaware + eClerx) -----------------
class OracleHCMScraper(Scraper):
    """
    Oracle Cloud HCM careers sites, plain REST API (no browser):
      1. list every opening (findReqs finder, newest first, offset paging)
      2. cheap filters first (country, city, title, date, already saved)
      3. open the detail record of the remaining jobs (several at once) and build the row
    """
    key = "job_id"
    LIST_DATE_FIELDS = ("PostedDate", "PostingStartDate", "ExternalPostedStartDate", "PostingDate")
    DETAIL_DATE_FIELDS = ("ExternalPostedStartDate", "PostedDate", "PostingStartDate",
                          "ExternalPostedDate", "PostingDate")

    def __init__(self, cfg):
        self.cfg = cfg
        self.host = cfg["host"].rstrip("/")
        self.site = cfg["site"]
        self.api = f"{self.host}/hcmRestApi/resources/latest"
        self.location_id = cfg.get("location_id")
        self.server_search = cfg.get("server_keyword_search", True)
        self.country_scoped = bool(self.location_id)
        self.headers = {"Accept": "application/json"}
        self._location_checked = False

    def is_complete(self, row):
        # rows saved with a blank Location / Posted Date are scraped again
        return bool(row.get("description") and row.get("location")
                    and (row.get("posted_date") or not RESCRAPE_MISSING_DATES))

    # ---- small helpers ----
    @staticmethod
    def first(d, *keys):
        for k in keys:
            v = d.get(k)
            if v not in (None, "", [], {}):
                return v
        return ""

    @staticmethod
    def html_to_text(raw):
        """HTML -> text that keeps line breaks and '- ' bullets (needed to find skills)."""
        if not raw:
            return ""
        soup = BeautifulSoup(str(raw), "html.parser")
        for li in soup.find_all("li"):
            li.insert_before("\n- ")
        for br in soup.find_all(["br", "p", "div", "h1", "h2", "h3", "h4", "tr"]):
            br.insert_after("\n")
        text = soup.get_text("")
        text = re.sub(r"[ \t\xa0]+", " ", text)
        text = re.sub(r"\n\s*\n+", "\n", text)
        return text.strip()

    @staticmethod
    def find_experience(*texts):
        blob = " ".join(t for t in texts if t)
        m = re.search(r"(\d{1,2})\s*(?:-|–|to)\s*(\d{1,2})\s*\+?\s*(?:years|yrs|year)", blob, re.I)
        if m:
            return f"{m.group(1)}-{m.group(2)} years"
        m = re.search(r"(\d{1,2})\s*\+\s*(?:years|yrs|year)", blob, re.I)
        if m:
            return f"{m.group(1)}+ years"
        m = re.search(r"(?:minimum|at least|min\.?)\s*(?:of\s*)?(\d{1,2})\s*(?:years|yrs|year)", blob, re.I)
        if m:
            return f"{m.group(1)}+ years"
        m = re.search(r"(\d{1,2})\s*(?:years|yrs|year)", blob, re.I)
        return f"{m.group(1)} years" if m else ""

    @staticmethod
    def find_skills(text):
        """'Skills: a, b' on one line, or the bullet lines under a 'Skills' heading."""
        stop = ("responsibilit", "qualification", "benefit", "about", "what we", "who we",
                "education", "apply", "experience")
        lines = [l.strip() for l in text.splitlines() if l.strip()]
        for i, line in enumerate(lines):
            low = line.lower().rstrip(":").strip()
            if len(low) < 70 and "skill" in low:
                if ":" in line and line.split(":", 1)[1].strip():
                    return line.split(":", 1)[1].strip()
                picked = []
                for nxt in lines[i + 1:i + 10]:
                    if nxt.endswith(":") or any(nxt.lower().startswith(x) for x in stop):
                        break
                    picked.append(nxt.lstrip("-•* ").strip())
                if picked:
                    return "; ".join(picked)
        return ""

    def match_cities(self, location_text):
        low = (location_text or "").lower()
        return [c for c, words in (self.cfg.get("cities") or {}).items()
                if any(w in low for w in words)]

    def listing_locations(self, j):
        parts = [str(self.first(j, "PrimaryLocation", "Location"))]
        for sec in j.get("secondaryLocations") or []:
            parts.append(str(self.first(sec, "Name", "LocationName", "PrimaryLocation")))
        return " | ".join(p for p in parts if p)

    def listing_countries(self, j):
        out = [j.get("PrimaryLocationCountry")]
        for sec in j.get("secondaryLocations") or []:
            if isinstance(sec, dict):
                out.append(self.first(sec, "Country", "CountryCode", "PrimaryLocationCountry"))
        return [c for c in out if c]

    def pick_date(self, record, fields):
        """First readable date among the named fields -> (YYYY-MM-DD, 'field name')."""
        iso, label, _ = first_valid_date([(f, record.get(f)) for f in fields])
        return iso, label

    @staticmethod
    def date_like_keys(*records):
        keys = set()
        for rec in records:
            keys.update(k for k in rec if re.search(r"post|date", k, re.I))
        return sorted(keys)[:12]

    # ---- API ----
    def get_json(self, url, params):
        return http_get(url, params=params, headers=self.headers, as_json=True, label=url[-60:])

    def list_page(self, offset, keyword, with_location):
        parts = [f"siteNumber={self.site}"]
        kw = (keyword or "").replace('"', " ").replace(",", " ").strip()
        if kw:
            parts.append(f'keyword="{kw}"')
        if with_location and self.location_id:
            parts.append(f"locationId={self.location_id}")
        parts += [f"limit={self.cfg['page_size']}", f"offset={offset}", "sortBy=POSTING_DATES_DESC"]
        params = {"onlyData": "true", "finder": "findReqs;" + ",".join(parts),
                  "expand": "requisitionList.secondaryLocations"}
        url = f"{self.api}/recruitingCEJobRequisitions"
        try:
            return self.get_json(url, params)
        except HttpError:
            params.pop("expand")                    # some tenants reject the expand
            return self.get_json(url, params)

    def check_location_id(self):
        """Once per run: does the country filter (locationId) really return jobs?"""
        if self._location_checked or not self.location_id:
            return
        self._location_checked = True
        try:
            data = self.list_page(0, None, True)
            item = (data.get("items") or [{}])[0]
            total = item.get("TotalJobsCount", len(item.get("requisitionList") or []))
            problem = "" if total else "the country id returned no jobs"
        except HttpError as e:
            problem = f"country filter check failed ({str(e)[:80]})"
        if problem:
            print(f"  {self.name}: {problem} - listing all jobs and filtering by country here instead")
            self.location_id = None
            self.country_scoped = False

    def fetch_all_listings(self, keyword):
        """Walk every page. Next offset = jobs actually received, so a short page skips nothing."""
        self.check_location_id()
        jobs, seen, offset, total, pages = [], set(), 0, None, 0
        max_pages = self.cfg.get("max_pages") or MAX_LISTING_PAGES
        while True:
            try:
                data = self.list_page(offset, keyword, True)
            except HttpError as e:
                if offset == 0 and keyword:         # keyword search rejected -> list everything
                    print(f"  keyword search failed ({str(e)[:80]}); listing all jobs instead")
                    keyword = None
                    continue
                self.error(f"{self.name}: list page at offset {offset} failed ({str(e)[:100]}); "
                           f"using the {len(jobs)} jobs received so far")
                break
            pages += 1
            self.count("pages")
            item = (data.get("items") or [{}])[0]
            batch = item.get("requisitionList") or []
            if total is None:
                total = item.get("TotalJobsCount", len(batch))
                save_raw(self.name, "list_page", {"TotalJobsCount": total, "requisitionList": batch[:3]})
            new = 0
            for j in batch:
                jid = str(self.first(j, "Id", "RequisitionId"))
                if jid not in seen:
                    seen.add(jid)
                    jobs.append(j)
                    new += 1
            print(f"  {self.name} list page {pages}: {len(batch)} jobs, {len(jobs)} / {total} collected")
            if not batch or new == 0:
                break
            offset += len(batch)
            if total and offset >= total:
                break
            if pages >= max_pages:
                print(f"  Reached max_pages ({max_pages}).")
                break
            time.sleep(0.2)
        self.count("found", len(jobs))
        return jobs

    def fetch_detail(self, job_id):
        params = {"onlyData": "true", "expand": "all",
                  "finder": f'ById;Id="{job_id}",siteNumber={self.site}'}
        data = self.get_json(f"{self.api}/recruitingCEJobRequisitionDetails", params)
        items = data.get("items") or []
        return items[0] if items else {}

    def open_job(self, cand):
        """Worker thread: download one detail record."""
        try:
            return self.fetch_detail(cand["job_id"])
        finally:
            time.sleep(self.cfg.get("delay", 0.3))

    # ---- main ----
    def run(self, done, emit, keyword=None):
        cfg = self.cfg
        listings = self.fetch_all_listings(keyword)
        cutoff = date.today() - timedelta(days=self.days_back) if self.days_back else None
        has_cities = bool(cfg.get("cities"))

        # cheap filters first - no detail request needed
        candidates = []
        for j in listings:
            job_id = str(self.first(j, "Id", "RequisitionId"))
            if job_id in done:
                self.count("duplicates")
                continue
            title = str(self.first(j, "Title", "Name"))
            loc = self.listing_locations(j)
            countries = self.listing_countries(j)
            if is_excluded(title):
                self.bump("excluded keyword in title")
                continue
            if has_cities and not self.match_cities(loc):
                self.bump("other city")
                continue
            # With a per-site city list the location text may lack the country name, so
            # then only the site's own country codes are trusted.
            if COUNTRY_ONLY and not is_country(countries, loc, self.country_scoped,
                                               use_text=not has_cities):
                self.bump(f"not {COUNTRY}")
                continue
            posted, src = self.pick_date(j, self.LIST_DATE_FIELDS)
            if cutoff and posted and date.fromisoformat(posted) < cutoff:
                self.bump(f"older than {self.days_back} days")
                continue
            candidates.append({"job_id": job_id, "j": j, "title": title, "loc": loc,
                               "countries": countries, "posted": posted, "src": src})
        print(f"  {len(candidates)} jobs to open for details")

        for n, (cand, d, err) in enumerate(parallel(self.open_job, candidates), 1):
            j, job_id, title, loc = cand["j"], cand["job_id"], cand["title"], cand["loc"]
            if err is not None:
                self.error(f"{self.name} detail request failed for {job_id} {title[:40]}: {str(err)[:90]}")
                d = {}
            save_raw(self.name, "job_detail", d)
            desc = self.html_to_text(self.first(d, "ExternalDescriptionStr", "Description",
                                                "ShortDescriptionStr")
                                     or self.first(j, "ShortDescriptionStr"))
            qual = self.html_to_text(self.first(d, "ExternalQualificationsStr", "Qualifications"))
            resp = self.html_to_text(self.first(d, "ExternalResponsibilitiesStr", "Responsibilities"))
            corp = (self.html_to_text(d.get("CorporateDescriptionStr"))
                    if cfg.get("corporate_description") else "")
            skills = [self.first(d, "skills", "Skills", "RequiredSkills")]
            for section in (desc, qual, resp):
                section_skills = self.find_skills(section)
                if section_skills:
                    skills.append(normalize_skill_section(section_skills))
            skills.append(extract_skills_from_description(" ".join((desc, qual, resp))))
            skills = normalize_skills(skills)

            # posted date: listing field -> detail field -> (never invented)
            posted, src = cand["posted"], f"list {cand['src']}"
            if not posted:
                posted, label = self.pick_date(d, self.DETAIL_DATE_FIELDS)
                src = f"detail {label}"
            reason = ""
            if not posted:
                reason = ("detail request failed" if err is not None else
                          f"no readable date field in the list/detail record "
                          f"(date-like fields seen: {self.date_like_keys(j, d) or 'none'})")
            self.note_date(job_id, posted, src, reason)

            countries = cand["countries"] + ([d.get("PrimaryLocationCountry")]
                                             if d.get("PrimaryLocationCountry") else [])
            row = make_row(self.name, job_id=job_id, title=title, location=loc,
                           experience_text=self.find_experience(qual, desc, resp, title),
                           skills=skills, posted_date=posted,
                           job_link=f"{self.host}/hcmUI/CandidateExperience/en/sites/"
                                    f"{self.site}/job/{job_id}",
                           description=clean_text(" ".join(x for x in (desc, resp, qual, corp) if x)),
                           country=country_name(countries, loc, self.country_scoped))
            self.validate(row)
            if self.accept(row):
                emit(row)
                print(f"  [{n}/{len(candidates)}] {title[:42]:43} {loc[:24]:25} "
                      f"{row['posted_date'] or 'no date'}")
            time.sleep(0)


class HexawareScraper(OracleHCMScraper):
    """Hexaware uses Oracle Cloud HCM; the REST API has everything (no browser needed)."""
    name = "hexaware"

    def __init__(self, cfg=HEXAWARE):
        super().__init__(cfg)


class EclerxScraper(OracleHCMScraper):
    """eClerx uses Oracle Cloud HCM; same REST API, plus its own city list before opening a job."""
    name = "eclerx"

    def __init__(self, cfg=ECLERX):
        super().__init__(cfg)


# ------------------------ PwC (listing-page site) -----------------------
class ListingScraper(Scraper):
    """
    Shared logic for sites with a search-results page + one page per job:
      1. collect_job_links()  - walk result pages (?from=0,10,20...) and gather job URLs
      2. parse_job()          - open each job, call extract() (site specific), apply filters
    Subclasses only implement extract() (and optionally read_listing()).
    """
    key = "job_link"
    job_link_selector = "a[href*='/job/']"
    search_param = None   # URL parameter that carries the keyword (set per site)

    def __init__(self, cfg):
        self.cfg = cfg
        self.keyword = None
        self.server_search = cfg.get("server_keyword_search", True)
        self.listing_info = {}      # job id (lower case) -> data the results page already shows
        self.total_hits = None

    # -- step 1: links --
    def page_url(self, n):
        parts = urlparse(self.cfg["search_url"])
        q = dict(parse_qsl(parts.query))
        q.update({"from": n * self.cfg["page_size"], "s": 1})
        if self.keyword and self.search_param:
            q[self.search_param] = self.keyword
        return urlunparse(parts._replace(query=urlencode(q)))

    @staticmethod
    def clean_url(href, page):
        absolute = page.evaluate("u => new URL(u, location.href).href", href)
        return absolute.split("?")[0].split("#")[0]

    def read_listing(self, page):
        """Hook: read extra data (total hits, posted dates) from a results page."""

    def collect_job_links(self, page):
        links = {}
        self.total_hits = None
        max_pages = self.cfg.get("max_pages") or MAX_LISTING_PAGES
        for page_no in range(max_pages):
            url = self.page_url(page_no)
            if not safe_goto(page, url):
                self.error(f"could not open results page {page_no + 1} ({url[:90]})")
                break
            if page_no == 0:
                dismiss_cookie_banner(page)
            try:
                page.wait_for_selector(self.job_link_selector, timeout=15000)
            except PWTimeout:
                if page_no == 0:
                    print("  No job links on the first results page (no jobs for this search, "
                          "or the site blocked / changed).")
                else:
                    print("  No job links on this page - reached the end.")
                break
            self.count("pages")
            self.read_listing(page)
            before = len(links)
            for a in page.locator(self.job_link_selector).all():
                href = a.get_attribute("href")
                if href:
                    links[self.clean_url(href, page)] = True
            total_text = f" of ~{self.total_hits}" if self.total_hits else ""
            print(f"  Results page {page_no + 1}: {len(links)}{total_text} unique links so far")
            if len(links) == before:          # nothing new -> last page
                break
            if self.total_hits and len(links) >= self.total_hits:
                break
            pause()
        return list(links)

    # -- step 2: one job --
    def extract(self, page, url):
        """Return dict with: job_id, title, location, countries, description, posted."""
        raise NotImplementedError

    def listing_for(self, url):
        m = re.search(r"/job/([^/?#]+)", url)
        return self.listing_info.get(m.group(1).lower()) if m else None

    def parse_job(self, page, url):
        f = self.extract(page, url)
        if f is None:
            self.error(f"could not open job page {url[:100]}")
            return None
        self.note_date(f["job_id"], f["posted"], f.get("posted_source", ""), f.get("date_reason", ""))
        if COUNTRY_ONLY and not is_country(f["countries"], f["location"], self.country_scoped):
            self.bump(f"not {COUNTRY}")
            return None
        row = make_row(self.name, job_id=f["job_id"], title=f["title"], location=f["location"],
                       posted_date=f["posted"], job_link=url, description=f["description"],
                       skills=f.get("skills") or "",
                       country=country_name(f["countries"], f["location"], self.country_scoped))
        self.validate(row)
        return row if self.accept(row) else None

    def run(self, done, emit, keyword=None):
        self.keyword = keyword
        cutoff = date.today() - timedelta(days=self.days_back) if self.days_back else None
        with browser_page(self.headless, block_heavy=self.cfg.get("block_resources", False)) as (ctx, page):
            links = self.collect_job_links(page)
            self.count("found", len(links))
            todo = []
            for link in links:
                if link in done:
                    self.count("duplicates")
                    continue
                info = self.listing_for(link)            # what the results page already showed
                if info:
                    if is_excluded(info.get("title") or ""):
                        self.bump("excluded keyword in title")
                        continue
                    if COUNTRY_ONLY and info.get("country") and not is_country([info["country"]], ""):
                        self.bump(f"not {COUNTRY}")
                        continue
                    listed = normalize_date(info.get("posted"))
                    if cutoff and listed and date.fromisoformat(listed) < cutoff:
                        self.bump(f"older than {self.days_back} days")
                        continue
                todo.append(link)
            print(f"  {len(todo)} new jobs to scrape")
            for i, url in enumerate(todo, 1):
                try:
                    row = self.parse_job(page, url)
                except Exception as e:        # one bad page must not kill the run
                    self.error(f"{url[:90]} -> {str(e)[:100]}")
                    continue
                if row:
                    emit(row)
                    print(f"  [{i}/{len(todo)}] {row['job_id']} - {row['title']} | "
                          f"{row['location']} | {row['posted_date'] or 'no date'}")
                elif i % 25 == 0:
                    print(f"  [{i}/{len(todo)}] opened so far")
                time.sleep(self.cfg.get("detail_delay", 0.5) * random.uniform(0.7, 1.5))


class PwCScraper(ListingScraper):
    name = "pwc"
    search_param = "keywords"

    def __init__(self, cfg=PWC):
        super().__init__(cfg)
        self._cookie_done = False

    # ---- data PwC's platform (Phenom) already embeds in each page ----
    def parse_listing_data(self, data):
        """Search-results data: total number of hits + posted date etc. of each listed job."""
        if not isinstance(data, dict):
            return
        total = data.get("totalHits")
        try:
            self.total_hits = int(total) if total not in (None, "") else self.total_hits
        except (TypeError, ValueError):
            pass
        jobs = (data.get("data") or {}).get("jobs") or []
        for job in jobs:
            if not isinstance(job, dict):
                continue
            info = {"posted": job.get("postedDate"), "title": job.get("title"),
                    "country": job.get("country")}
            for k in ("jobId", "jobSeqNo", "reqId"):
                if job.get(k):
                    self.listing_info[str(job[k]).lower()] = info

    def read_listing(self, page):
        try:
            raw = page.evaluate("""() => { try {
                const d = window.phApp && phApp.ddo && phApp.ddo.eagerLoadRefineSearch;
                return d ? JSON.stringify(d) : null; } catch (e) { return null; } }""")
            data = json.loads(raw) if raw else None
        except Exception:
            data = None
        if data:
            save_raw("pwc", "search_results", data)
            self.parse_listing_data(data)

    @staticmethod
    def read_job_data(page):
        try:
            raw = page.evaluate("""() => { try {
                const j = phApp.ddo.jobDetail.data.job;
                return j ? JSON.stringify(j) : null; } catch (e) { return null; } }""")
            return json.loads(raw) if raw else {}
        except Exception:
            return {}

    def parse_page(self, html_text, url, job_data=None, listing=None):
        """Job page HTML (+ the page's own data) -> the fields of one job."""
        job_data, listing = job_data or {}, listing or {}
        soup = BeautifulSoup(html_text, "html.parser")
        data = get_jobposting_jsonld(soup)

        ident = data.get("identifier")
        job_id = (ident.get("value") if isinstance(ident, dict) else ident) or ""
        if not job_id:
            m = re.search(r"/job/([^/?#]+)", url)
            job_id = m.group(1) if m else (job_data.get("jobId") or "")

        h1 = soup.find("h1")
        title = data.get("title") or (h1.get_text(strip=True) if h1 else "") or job_data.get("title") or ""
        location, countries = jsonld_location(data)
        if not location:
            location = job_data.get("location") or job_data.get("cityStateCountry") or ""
        if not countries and job_data.get("country"):
            countries = [job_data["country"]]

        if data.get("description"):
            description = clean_text(data["description"])
        elif job_data.get("description"):
            description = clean_text(job_data["description"])
        else:
            description = clean_text((soup.find("main") or soup).get_text("\n", strip=True))

        posted, source, problems = first_valid_date([
            ("json-ld datePosted", data.get("datePosted")),
            ("page data postedDate", job_data.get("postedDate")),
            ("search results postedDate", listing.get("posted")),
        ])
        reason = "" if posted else ("no datePosted in the page's JSON-LD, page data or search results"
                                    + (f" [{'; '.join(problems)}]" if problems else ""))
        return {"job_id": job_id, "title": title, "location": location, "countries": countries,
                "description": description, "posted": posted,
                "posted_source": source, "date_reason": reason,
                "skills": normalize_skills([
                    data.get("skills"),
                    extract_skills_from_description(description),
                ])}

    def extract(self, page, url):
        if not safe_goto(page, url, idle=False):      # data is in the first HTML; no slow network wait
            return None
        if not self._cookie_done:
            dismiss_cookie_banner(page)
            self._cookie_done = True
        html_text = page.content()
        save_raw("pwc", "job_page", html_text)
        return self.parse_page(html_text, url, self.read_job_data(page), self.listing_for(url))


# ------------------------------ Birlasoft -------------------------------
# A line like "Required Skills", "Preferred Skills", "Soft Skills:" starts a skills section
BIRLA_SKILL_HEADING = re.compile(
    r"^(?:[A-Za-z&/+-]+\s){0,2}skills?(?:\s(?:required|needed|set))?\s*:?$", re.I)
# A line like "Qualifications" or "Responsibilities" ends a skills section
BIRLA_OTHER_HEADING = re.compile(
    r"^(qualifications?|responsibilities|key responsibilities|education|"
    r"requirements?|experience|about us|about the role|job description|"
    r"roles? and responsibilities|benefits)\s*:?$", re.I)


class BirlasoftScraper(Scraper):
    """
    SAP SuccessFactors portal (plain HTML, no browser needed).
      1. read list pages newest-first (the site's own ?q= search handles the keyword);
         jobs older than days_back are skipped, and reading stops early only when the
         list is verifiably sorted newest-first and a whole page is older
      2. open each job page (several at once) for ID, location, skills, experience,
         description and the posted date
    """
    name = "birlasoft"
    key = "job_link"            # known before opening the job, so finished jobs are skipped fast
    country_scoped = True       # list_url is already the India list

    def __init__(self, cfg=BIRLASOFT):
        self.cfg = cfg
        self.server_search = cfg.get("server_keyword_search", True)

    # ---- download ----
    def get_html(self, url):
        return http_get(url, label=url[-70:])

    # ---- list page ----
    @staticmethod
    def parse_date(text):
        """'Oct 25, 2026' (or any other format) -> date (None if not found)."""
        iso = normalize_date(text)
        return date.fromisoformat(iso) if iso else None

    def list_page_jobs(self, page_html):
        """-> (jobs, total_number_of_jobs_or_None). Each job's 'posted' is YYYY-MM-DD or ''."""
        soup = BeautifulSoup(page_html, "html.parser")
        jobs, seen = [], set()
        for row in soup.find_all("tr"):
            link = row.find("a", href=re.compile(r"/job/"))
            if not link:
                continue
            url = self.cfg["base_url"] + link["href"] if link["href"].startswith("/") else link["href"]
            if url in seen:                          # each job appears twice in a row
                continue
            seen.add(url)
            loc = row.select_one("span.jobLocation")
            date_el = row.select_one("span.jobDate, .jobDate")
            posted = normalize_date(date_el.get_text(" ", strip=True)) if date_el else ""
            if not posted:
                posted = normalize_date(row.get_text(" ", strip=True))
            jobs.append({
                "title": link.get_text(strip=True),
                "url": url,
                "location": loc.get_text(strip=True) if loc else "",
                "posted": posted,
            })
        total = None
        label = soup.select_one(".paginationLabel, .pagination-label")
        if label:
            m = re.search(r"\bof\s+([\d,]+)", label.get_text(" ", strip=True))
            if m:
                total = int(m.group(1).replace(",", ""))
        return jobs, total

    # ---- job page ----
    @staticmethod
    def find_experience(text):
        m = re.search(r"\d+\s*(?:\+|-|–|to)?\s*\d*\s*\+?\s*(?:years|yrs|year)", text, re.I)
        return m.group(0).strip() if m else ""

    @staticmethod
    def find_skills(text):
        """Skills from 'Azure SQL DB - PL4 (Mandatory)' lines and bullet lists under '... Skills'."""
        skills = []
        for m in re.finditer(r"^(.+?)\s*-\s*PL\d\s*\((Mandatory|Optional)\)\s*$", text, re.M):
            skills.append(f"{m.group(1).strip()} ({m.group(2)})")

        in_skills = False
        for line in text.splitlines():
            clean = line.strip().lstrip("•·●▪■◦-*–— \t").strip()
            if not clean:
                continue
            if re.search(r"-\s*PL\d", clean) or "M/O flag" in clean:
                in_skills = False
                continue
            if BIRLA_SKILL_HEADING.match(clean):
                in_skills = True
                continue
            inline = re.match(r"^(?:[A-Za-z&/+-]+\s){0,2}skills?\s*:\s*(.+)$", clean, re.I)
            if inline:
                skills.append(inline.group(1).strip())
                continue
            if BIRLA_OTHER_HEADING.match(clean):
                in_skills = False
                continue
            if in_skills:
                skills.append(clean)
        return "; ".join(dict.fromkeys(skills))      # no duplicates, keep order

    def parse_job_html(self, page_html):
        soup = BeautifulSoup(page_html, "html.parser")
        text = soup.get_text("\n", strip=True)

        def after(label):
            """Value on the same line as, or the line after, a label like 'Requisition ID:'."""
            m = re.search(rf"^{re.escape(label)}\s*(.*)$", text, re.M)
            if m and m.group(1).strip():
                return m.group(1).strip()
            m = re.search(rf"^{re.escape(label)}\s*\n(.+)$", text, re.M)
            return m.group(1).strip() if m else ""

        description = ""
        start = text.find("Description:")
        if start != -1:
            body = text[start + len("Description:"):]
            end = body.find("Apply now")
            description = body[:end] if end != -1 else body
        if not description.strip():
            el = soup.select_one("span.jobdescription, div.jobdescription, [itemprop='description']")
            if el:
                description = el.get_text("\n", strip=True)

        skills = normalize_skills([
            normalize_skill_section(self.find_skills(description)),
            extract_skills_from_description(description),
        ])
        cut = description.find("Skills with M/O flag")      # drop the long skills list at the bottom
        if cut != -1:
            description = description[:cut]
        description = " ".join(description.split())

        # posted date: the job page's own datePosted, then a visible "Date:" style label
        posted, source, problems = html_posted_date(soup)
        if not posted:
            for label in ("Date:", "Posted Date:", "Date Posted:", "Posted:"):
                posted = normalize_date(after(label))
                if posted:
                    source = f"job page '{label}'"
                    break
        reason = "" if posted else ("job page has no readable datePosted / Date label"
                                    + (f" [{'; '.join(problems)}]" if problems else ""))
        return {"job_id": after("Requisition ID:"), "location": after("Location:"),
                "skills": skills, "experience": self.find_experience(description),
                "description": description, "posted": posted,
                "posted_source": source, "date_reason": reason}

    def job_details(self, url):
        page_html = self.get_html(url)
        save_raw("birlasoft", "job_page", page_html)
        return self.parse_job_html(page_html)

    def open_job(self, job):
        """Worker thread: download and parse one job page."""
        try:
            return self.job_details(job["url"])
        finally:
            time.sleep(self.cfg.get("delay", 0.5))

    # ---- main ----
    def run(self, done, emit, keyword=None):
        cfg = self.cfg
        cutoff = date.today() - timedelta(days=self.days_back) if self.days_back else None
        cutoff_iso = cutoff.isoformat() if cutoff else None
        max_pages = cfg.get("max_pages") or MAX_LISTING_PAGES

        # Step 1: list pages (newest first)
        wanted, seen_urls, total = [], set(), None
        sorted_ok, last_date = True, ""
        for page_no in range(max_pages):
            offset = page_no * cfg["page_size"]
            base = cfg["list_url"] if offset == 0 else f"{cfg['list_url']}{offset}/"
            url = base + "?" + urlencode({"q": keyword or "", "sortColumn": "referencedate",
                                          "sortDirection": "desc"})
            try:
                page_html = self.get_html(url)
                page_jobs, page_total = self.list_page_jobs(page_html)
            except Exception as e:
                self.error(f"Birlasoft list page {page_no + 1} failed ({e}); "
                           f"continuing with the {len(wanted)} jobs found so far")
                break
            if page_no == 0:
                save_raw("birlasoft", "list_page", page_html)
            self.count("pages")
            total = total or page_total
            new_jobs = [j for j in page_jobs if j["url"] not in seen_urls]
            print(f"  Birlasoft list page {page_no + 1}: {len(page_jobs)} jobs, "
                  f"{len(seen_urls) + len(new_jobs)}{f' / {total}' if total else ''} seen")
            if not page_jobs or not new_jobs:
                break
            self.count("found", len(new_jobs))
            for job in new_jobs:
                seen_urls.add(job["url"])
                if job["posted"]:
                    if last_date and job["posted"] > last_date:
                        sorted_ok = False              # list is NOT newest-first: never stop early
                    last_date = job["posted"]
                if job["url"] in done:
                    self.count("duplicates")
                elif cutoff_iso and job["posted"] and job["posted"] < cutoff_iso:
                    self.bump(f"older than {self.days_back} days")
                else:
                    wanted.append(job)
            all_dated = all(j["posted"] for j in new_jobs)
            if (cfg.get("stop_when_older", True) and cutoff_iso and sorted_ok and all_dated
                    and all(j["posted"] < cutoff_iso for j in new_jobs)):
                print("  whole page is older than the date limit (list is newest-first) - stopping.")
                break
            if total and len(seen_urls) >= total:
                break
            time.sleep(cfg["delay"])
        print(f"  {len(wanted)} new jobs to open for details")

        # Step 2: each job page (several at once)
        for i, (job, d, err) in enumerate(parallel(self.open_job, wanted), 1):
            if err is not None:
                self.error(f"Birlasoft job page failed {job['url'][-60:]} -> {str(err)[:90]}")
                continue
            location = d["location"] or job["location"]
            job_id = d["job_id"] or id_from_link(job["url"])
            posted, source, reason = d["posted"], d["posted_source"], d["date_reason"]
            if not posted and job["posted"]:
                posted, source, reason = job["posted"], "list page date", ""
            self.note_date(job_id, posted, source, reason)
            row = make_row(self.name, job_id=job_id, title=job["title"], location=location,
                           experience_text=d["experience"], skills=d["skills"],
                           posted_date=posted, job_link=job["url"], description=d["description"],
                           country=country_name([], location, self.country_scoped))
            self.validate(row)
            if self.accept(row):
                emit(row)
                print(f"  [{i}/{len(wanted)}] {row['title']} | {row['posted_date'] or 'no date'}")


# ============================== 5. DATABASE ==============================
class Database:
    """
    SQLite database. Same rows as the CSV file.
    PRIMARY KEY (source, job_id): saving the same job again updates it, never duplicates it.
    A database made by an older version gets any new column (e.g. country) added automatically.
    """
    INT_COLS = ("min_experience", "max_experience")

    def __init__(self, path=DB_PATH, table=DB_TABLE):
        self.path = path
        self.table = table
        self.conn = sqlite3.connect(path)
        col_defs = ", ".join(f"{c} {'INTEGER' if c in self.INT_COLS else 'TEXT'}" for c in COLUMNS)
        self.conn.execute(f"CREATE TABLE IF NOT EXISTS {table} ({col_defs}, "
                          f"PRIMARY KEY (source, job_id))")
        existing = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
        for c in COLUMNS:
            if c not in existing:
                kind = "INTEGER" if c in self.INT_COLS else "TEXT"
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {c} {kind}")
                print(f"  SQL: added the new column '{c}' to table '{table}'")
        self.conn.commit()
        updates = ", ".join(f"{c}=excluded.{c}" for c in COLUMNS if c not in ("source", "job_id"))
        self.sql = (f"INSERT INTO {table} ({', '.join(COLUMNS)}) "
                    f"VALUES ({', '.join('?' * len(COLUMNS))}) "
                    f"ON CONFLICT(source, job_id) DO UPDATE SET {updates}")

    def _values(self, row):
        out = []
        for c in COLUMNS:
            v = row.get(c, "")
            if c in self.INT_COLS:
                v = int(v) if str(v).strip().isdigit() else None
            out.append(v)
        return out

    def upsert(self, rows):
        skipped = [r for r in rows if not r.get("job_id")]
        if skipped:
            print(f"  [warn] {len(skipped)} rows have no job_id, so they are not saved in SQL")
        rows = [r for r in rows if r.get("job_id")]
        self.conn.executemany(self.sql, [self._values(r) for r in rows])
        self.conn.commit()

    def count(self):
        return self.conn.execute(f"SELECT COUNT(*) FROM {self.table}").fetchone()[0]

    def close(self):
        self.conn.close()


class NoDatabase:
    """Used when SAVE_TO_SQL = False: same methods, does nothing."""
    def upsert(self, rows):
        pass

    def count(self):
        return 0

    def close(self):
        pass


# ================================ 6. MAIN ================================
SCRAPERS = {
    "capgemini": CapgeminiScraper,
    "hexaware": HexawareScraper,
    "pwc": PwCScraper,
    "eclerx": EclerxScraper,
    "birlasoft": BirlasoftScraper,
}


def run_one(name, keywords, db, limit=None, days=None):
    """
    One site: resume -> search each keyword -> save every row to all_jobs.csv + SQL -> dedupe.
    Never raises: a failure is recorded in the result so the other companies still run.
    """
    scraper = SCRAPERS[name]()
    scraper.days_back = days                    # DAYS_BACK from config.py
    scraper.reset_stats()
    store = Store(scraper)
    result = {"company": name, "status": "ok", "new": 0, "total_rows": 0, "scraper": scraper}
    print(f"\n===== {name.upper()} =====")

    try:
        old = store.prepare()                   # resume: load + clean this site's saved rows
        db.upsert(old.to_dict("records"))       # make sure SQL has everything the CSV has
        done = store.done_keys()
    except Exception as e:
        scraper.error(f"could not read the saved rows ({type(e).__name__}: {e})")
        result["status"] = "FAILED"
        return result
    print(f"  {len(done)} jobs already saved")

    def emit(row):
        store.append(row)                       # CSV
        db.upsert([row])                        # SQL
        done.add(row[scraper.key])
        result["new"] += 1
        if limit and result["new"] >= limit:
            raise LimitReached()

    # sites with their own search run once per keyword; otherwise everything is listed once
    terms = keywords if scraper.server_search else [None]
    for term in terms:
        print(f"  --- searching: {term or ', '.join(keywords)} ---")
        try:
            scraper.run(done, emit, term)
        except LimitReached:
            print(f"  Reached the limit of {limit} new jobs, stopping this site.")
            break
        except Exception as e:                  # one keyword failing must not stop the rest
            scraper.error(f"search '{term}' stopped: {type(e).__name__}: {e}")

    removed = 0
    try:
        df, removed = store.finalize()
        result["total_rows"] = len(df)
    except Exception as e:
        scraper.error(f"could not finish {store.path}: {e}")
    result["removed_duplicates"] = removed
    c = scraper.counts
    if c["errors"]:
        result["status"] = "FAILED" if (c["pages"] == 0 and result["new"] == 0) else "with errors"
    print(f"  {name}: {result['new']} new rows, {result['total_rows']} total -> {store.path}")
    return result


def merge_all():
    """Final duplicate check on the single all_jobs.csv (all companies together)."""
    path = out_path(MERGED_CSV)
    if not os.path.exists(path):
        print("Nothing to merge.")
        return
    merged = pd.read_csv(path, dtype=str, encoding="utf-8-sig").fillna("")
    for col in COLUMNS:
        if col not in merged.columns:
            merged[col] = ""
    merged = merged[COLUMNS]
    ident = merged["job_id"].str.strip()
    ident = ident.where(ident != "", merged["job_link"].str.strip())
    dup = (ident != "") & (merged["source"] + "|" + ident).duplicated(keep="last")
    merged = merged[~dup]
    tmp = path + ".tmp"
    try:
        merged.to_csv(tmp, index=False, encoding="utf-8-sig")
        os.replace(tmp, path)
    except PermissionError:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise SystemExit(f"Close {path} in Excel first, then run again.")
    print(f"\nTotal {len(merged)} jobs in {path}")
    print(merged["source"].value_counts().to_string())


def print_summary(results):
    """One table for all companies, then the details (why jobs were rejected, dates, errors)."""
    line = "=" * 92
    print(f"\n{line}\nSUMMARY (this run)\n{line}")
    print(f"{'company':10} {'status':11} {'pages':>5} {'listed':>7} {'new':>5} {'dupes':>6} "
          f"{'rejected':>8} {'dates ok':>8} {'no date':>7} {'errors':>6} {'in CSV':>7}")
    for r in results:
        s = r["scraper"]
        print(f"{r['company']:10} {r['status']:11} {s.counts['pages']:>5} {s.counts['found']:>7} "
              f"{r['new']:>5} {s.counts['duplicates']:>6} {sum(s.rejected.values()):>8} "
              f"{sum(s.date_sources.values()):>8} {sum(s.date_missing.values()):>7} "
              f"{s.counts['errors']:>6} {r['total_rows']:>7}")
    print("  listed = jobs the site listed (all keyword searches added together); "
          "dupes = already saved earlier;\n  dates ok / no date = of the jobs that were opened.")
    for r in results:
        s = r["scraper"]
        extra = []
        if s.rejected:
            extra.append("rejected: " + ", ".join(f"{n} {why}" for why, n in s.rejected.most_common()))
        if s.date_sources:
            extra.append("dates from: " + ", ".join(f"{n} {src}" for src, n in s.date_sources.most_common()))
        if s.date_missing:
            extra.append("dates EMPTY because: " + "; ".join(f"{n} x {why[:110]}"
                                                           for why, n in s.date_missing.most_common(3)))
        if s.warnings:
            extra.append("saved with empty fields: " + ", ".join(f"{n} {w}" for w, n in s.warnings.items()))
        if r.get("removed_duplicates"):
            extra.append(f"{r['removed_duplicates']} duplicate rows removed from the CSV")
        if s.error_log:
            shown = s.error_log[:5]
            extra.append("errors: " + " | ".join(m[:140] for m in shown)
                         + (f" (+{len(s.error_log) - 5} more)" if len(s.error_log) > 5 else ""))
        if extra:
            print(f"\n{r['company'].upper()}")
            for e in extra:
                print(f"  - {e}")


# Names accepted on the command line (spaces/case/dashes are ignored)
COMPANY_ALIASES = {
    "capgemini": "capgemini", "cap": "capgemini", "gemini": "capgemini",
    "hexaware": "hexaware",
    "birlasoft": "birlasoft", "bsoft": "birlasoft",
    "pwc": "pwc", "pricewaterhousecoopers": "pwc",
    "eclerx": "eclerx", "clerx": "eclerx",
}


def resolve_company(text):
    """'eClerx' / 'PwC' -> internal name, or None if unknown. 'all' -> 'all'."""
    key = re.sub(r"[^a-z]", "", (text or "").lower())
    return "all" if key in ("all", "everything") else COMPANY_ALIASES.get(key)


def to_keyword_list(value):
    """Accept a list ["a", "b"] or a string "a, b" -> clean list of keywords."""
    items = value.split(",") if isinstance(value, str) else (value or [])
    return [str(k).strip() for k in items if str(k).strip()]


def to_company_list(value):
    """
    Terminal words (list, or a "pwc, eclerx" string) -> (internal names, unknown names).
    "all" anywhere selects every company. Duplicates are removed, order kept.
    """
    items = value.split(",") if isinstance(value, str) else (value or [])
    names, unknown = [], []
    for item in items:
        for text in str(item).split(","):
            text = text.strip()
            if not text:
                continue
            name = resolve_company(text)
            if name is None:
                unknown.append(text)
            elif name == "all":
                names.extend(SCRAPERS)
            else:
                names.append(name)
    return list(dict.fromkeys(names)), unknown


def check_config(companies):
    """Stop with a clear message if config.py has a mistake."""
    errors = []
    required_site_keys = {
        "capgemini": ("CAPGEMINI", CAPGEMINI, ("api_url", "country_code", "search_param", "page_size")),
        "pwc": ("PwC", PWC, ("search_url", "page_size")),
        "hexaware": ("Hexaware", HEXAWARE, ("search_url", "host", "site", "page_size", "delay")),
        "eclerx": ("eClerx", ECLERX, ("host", "site", "page_size", "delay")),
        "birlasoft": ("Birlasoft", BIRLASOFT, ("base_url", "list_url", "page_size", "delay")),
    }
    for company in companies:
        site, settings, keys = required_site_keys[company]
        missing = [key for key in keys if key not in settings]
        if missing:
            errors.append(f"{site} config is missing required keys: {', '.join(missing)}.")
        else:
            blank = [key for key in keys if settings[key] is None or settings[key] == ""]
            if blank:
                errors.append(f"{site} config has empty required keys: {', '.join(blank)}.")
        max_pages = settings.get("max_pages")
        if max_pages is not None and (
            isinstance(max_pages, bool) or not isinstance(max_pages, int) or max_pages < 1
        ):
            errors.append(f"{site} max_pages must be a positive whole number, or None for all pages.")
        cities = settings.get("cities")
        if cities is not None and not isinstance(cities, dict):
            errors.append(f'{site} cities must be None or a dict like {{"Chennai": ["chennai"]}}.')
    if not to_keyword_list(CONFIG_KEYWORDS):
        errors.append("KEYWORDS is empty. Add at least one job role, e.g. ['data engineer'].")
    if DAYS_BACK is not None and (
        isinstance(DAYS_BACK, bool)
        or not isinstance(DAYS_BACK, int)
        or DAYS_BACK < 0
    ):
        errors.append("DAYS_BACK must be 0 or a positive whole number like 7 or 30, or None for all jobs.")
    if "hexaware" in companies and not HEXAWARE.get("search_url"):
        errors.append(f"No verified Hexaware country search URL is configured for {COUNTRY}.")
    if "birlasoft" in companies and not BIRLASOFT.get("list_url"):
        errors.append(f"No verified Birlasoft country list URL is configured for {COUNTRY}.")
    if MY_EXPERIENCE_YEARS is not None and not isinstance(MY_EXPERIENCE_YEARS, (int, float)):
        errors.append("MY_EXPERIENCE_YEARS must be a number like 3, or None.")
    if MAX_JOBS_PER_COMPANY is not None and (not isinstance(MAX_JOBS_PER_COMPANY, int)
                                             or MAX_JOBS_PER_COMPANY < 1):
        errors.append("MAX_JOBS_PER_COMPANY must be a whole number like 5, or None.")
    if CITIES is not None and not isinstance(CITIES, dict):
        errors.append('CITIES must be None or a dict like {"Chennai": ["chennai"]}.')
    if MIN_DELAY > MAX_DELAY:
        errors.append("MIN_DELAY must not be bigger than MAX_DELAY.")
    if not isinstance(WORKERS, int) or isinstance(WORKERS, bool) or WORKERS < 1:
        errors.append("WORKERS must be a whole number of 1 or more.")
    if not (isinstance(HTTP_TIMEOUT, (tuple, list)) and len(HTTP_TIMEOUT) == 2):
        errors.append("HTTP_TIMEOUT must look like (10, 60)  = (connect seconds, read seconds).")
    if errors:
        raise SystemExit("Please fix config.py:\n  - " + "\n  - ".join(errors))


def ensure_csv_writable():
    """Fail early (before any scraping) if all_jobs.csv is locked, e.g. open in Excel."""
    path = out_path(MERGED_CSV)
    if os.path.exists(path):
        try:
            open(path, "a").close()
        except PermissionError:
            raise SystemExit(f"Close {path} in Excel first, then run again.")


def main():
    # The ONLY terminal input is the company. Everything else comes from config.py.
    ap = argparse.ArgumentParser(
        description="Scrape jobs into all_jobs.csv. Other settings are in config.py.",
        epilog="examples:  python job_scraper.py Capgemini   |   python job_scraper.py all")
    ap.add_argument("company", nargs="+", metavar="company",
                    help="Capgemini | Hexaware | PwC | Birlasoft | eClerx | all")
    args = ap.parse_args()

    # 1. companies (from the command line only)
    names, unknown = to_company_list(args.company)
    if unknown:
        ap.error(f"unknown company {unknown}. Choose: {', '.join(SCRAPERS)} or all")
    check_config(names)
    if OUTPUT_DIR:
        os.makedirs(OUTPUT_DIR, exist_ok=True)
    ensure_csv_writable()

    skipped = [n for n in SCRAPERS if n not in names]

    # 2. keywords (config.py)
    KEYWORDS[:] = to_keyword_list(CONFIG_KEYWORDS)

    # 3. days back (config.py)
    days = DAYS_BACK or None                    # 0 / None = no date limit

    # 4. limit (config.py)
    limit = MAX_JOBS_PER_COMPANY

    skipped_text = f"  |  Skipped: {', '.join(skipped)}" if skipped else ""
    print(f"\nCountry: {COUNTRY}  |  Companies: {', '.join(names)}{skipped_text}")
    print(f"Searching for: {', '.join(KEYWORDS)}  |  Days: {days if days else 'all'}"
          f"{f'  |  Limit: {limit} per company' if limit else ''}")
    if EXCLUDE_KEYWORDS:
        print(f"Excluding titles with: {', '.join(EXCLUDE_KEYWORDS)}")
    if CITIES:
        print(f"Cities: {', '.join(CITIES)}")
    if MY_EXPERIENCE_YEARS is not None:
        print(f"Your experience: {MY_EXPERIENCE_YEARS} years")

    # 5. run the chosen scrapers; every job goes to all_jobs.csv (and SQL if switched on)
    db = Database(out_path(DB_PATH), DB_TABLE) if SAVE_TO_SQL else NoDatabase()
    try:
        results = [run_one(name, KEYWORDS, db, limit, days) for name in names]
        activity = sum(r["new"] + r["scraper"].counts["duplicates"] for r in results)

        if activity == 0:                   # nothing found: maybe a typo? offer a fix
            fixed = suggest_keywords()
            if [f.lower() for f in fixed] != [k.lower() for k in KEYWORDS]:
                print(f"\nNo jobs matched. Did you mean: {', '.join(fixed)} ?")
                if AUTO_RETRY_WITH_SUGGESTION:
                    print("Searching again with the corrected keywords "
                          "(AUTO_RETRY_WITH_SUGGESTION = True).")
                    KEYWORDS[:] = fixed
                    results = [run_one(name, KEYWORDS, db, limit, days) for name in names]
                    activity = sum(r["new"] + r["scraper"].counts["duplicates"] for r in results)
                else:
                    print("Update KEYWORDS in config.py if this is what you meant.")
            if activity == 0:
                print("\nStill 0 jobs. Try a shorter keyword (e.g. 'data' or 'python'), or "
                      "check the 'rejected' lines in the summary to see why jobs were dropped.")
        print_summary(results)
        merge_all()
        if SAVE_TO_SQL:
            print(f"SQL database: {out_path(DB_PATH)} (table '{DB_TABLE}') "
                  f"now has {db.count()} jobs")
    finally:
        db.close()


if __name__ == "__main__":
    main()