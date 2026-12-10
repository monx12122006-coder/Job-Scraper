"""
Combined job scraper  ->  Capgemini + Hexaware + PwC + Birlasoft + eClerx
=========================================================================
All settings live in config.py. Edit config.py, then run:

    python job_scraper.py

No questions are asked in the terminal.

Output files (in config.OUTPUT_DIR):
    capgemini_jobs.csv, hexaware_jobs.csv, pwc_jobs.csv, birlasoft_jobs.csv,
    eclerx_jobs.csv
    all_jobs.csv            <- all five merged
    jobs.db                 <- SQLite database, table "jobs"

Setup (run once):
    pip install playwright beautifulsoup4 pandas requests
    playwright install chromium

Optional one-off overrides (config.py is still the main place for settings):
    python job_scraper.py -c pwc -k "data engineer" -d 7 --limit 5

Re-running is safe: jobs already saved are skipped (resume support).

How the file is organised
    1. SETTINGS        - read from config.py
    2. HELPERS         - small shared functions (cleaning, dates, experience, browser)
    3. Store           - reads / appends / dedupes one CSV per site
    4. Scraper classes - one class per website (each one only has to implement run())
    5. Database        - SQLite storage
    6. main()          - checks config, runs the chosen scrapers, merges everything
"""

import argparse
import difflib
import html
import json
import os
import random
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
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
    SELECTED_COMPANIES,
    KEYWORDS as CONFIG_KEYWORDS, MATCH_DESCRIPTION,
    DAYS_BACK, KEEP_IF_NO_DATE,
    EXCLUDE_KEYWORDS, CITIES, MY_EXPERIENCE_YEARS, KEEP_IF_NO_EXPERIENCE,
    MAX_JOBS_PER_COMPANY, AUTO_RETRY_WITH_SUGGESTION,
    HEADLESS, MIN_DELAY, MAX_DELAY, RETRIES, PAGE_LOAD_TIMEOUT_MS, USER_AGENT,
    OUTPUT_DIR, MERGED_CSV, SAVE_TO_SQL, DB_PATH, DB_TABLE, COLUMNS,
    CAPGEMINI, PWC, HEXAWARE, ECLERX, BIRLASOFT,
)

KEYWORDS = []      # runtime list, filled in main() from config.KEYWORDS (do not edit here)


def out_path(filename):
    """Put an output file inside OUTPUT_DIR ("" = current folder)."""
    return os.path.join(OUTPUT_DIR, filename) if OUTPUT_DIR else filename
# ========================================================================


# =============================== 2. HELPERS =============================
class LimitReached(Exception):
    """Raised by emit() when MAX_JOBS_PER_COMPANY new jobs have been collected."""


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


def is_recent(posted, days_back):
    """True if posted (YYYY-MM-DD) is within the last days_back days."""
    if not days_back:
        return True
    try:
        d = datetime.strptime(str(posted)[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return KEEP_IF_NO_DATE
    return d >= date.today() - timedelta(days=days_back)


def is_country(countries, location_text):
    """True if the job is in COUNTRY. Unknown location -> keep it (cannot tell)."""
    wanted = {COUNTRY.lower()} | {str(c).lower() for c in COUNTRY_CODES}
    codes = {str(c).strip().lower() for c in countries if c}
    if codes:
        return bool(codes & wanted)
    return (not location_text) or COUNTRY.lower() in location_text.lower()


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


def make_row(source, job_id="", title="", location="", experience_text="", skills="",
             posted_date="", job_link="", description=""):
    """Build one row in the common format. Min/Max experience are worked out here."""
    exp_min, exp_max = parse_experience(experience_text)
    if not exp_min:
        exp_min, exp_max = parse_experience(description)
    return {
        "source": source,
        "keyword": "",                 # filled in by Scraper.accept()
        "job_id": str(job_id or ""),
        "title": (title or "").strip(),
        "location": location or "",
        "min_experience": exp_min,
        "max_experience": exp_max,
        "skills": skills or "",
        "posted_date": str(posted_date or "")[:10],
        "job_link": job_link or "",
        "description": description or "",
    }


@contextmanager
def browser_page(headless=HEADLESS, timeout=None):
    """Open Chromium, give back (context, page), always close it afterwards."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        ctx = browser.new_context(user_agent=USER_AGENT, locale="en-US",
                                  viewport={"width": 1400, "height": 900})
        if timeout:
            ctx.set_default_timeout(timeout)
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


def safe_goto(page, url):
    """Open a URL with retries and exponential backoff."""
    for attempt in range(1, RETRIES + 1):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=PAGE_LOAD_TIMEOUT_MS)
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
            btn.wait_for(state="visible", timeout=3000)
            btn.click()
            page.wait_for_timeout(1000)
            return
        except Exception:
            continue
    try:
        page.locator("section[ph-module='gdpr']").get_by_role(
            "button", name=re.compile(r"accept|agree|allow", re.I)).first.click(timeout=3000)
        page.wait_for_timeout(1000)
        return
    except Exception:
        pass
    # last resort: hide the popup with CSS
    page.add_style_tag(content="section[ph-module='gdpr'], #onetrust-consent-sdk "
                               "{display:none !important;}")


def get_jobposting_jsonld(soup):
    """Find the schema.org JobPosting block, if the page has one."""
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            blob = json.loads(tag.string or "")
        except json.JSONDecodeError:
            continue
        for item in (blob if isinstance(blob, list) else [blob]):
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
    """Drop duplicate jobs (newest wins). Rows with a blank key are kept, never merged."""
    blank = df[key].astype(str).str.strip() == ""
    return pd.concat([df[blank], df[~blank].drop_duplicates(subset=key, keep="last")])


class Store:
    """One CSV per site. Rows are appended as they are scraped, so a crash loses nothing."""

    def __init__(self, scraper):
        self.scraper = scraper
        self.path = out_path(f"{scraper.name}_jobs.csv")

    def _read(self):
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
        df["source"] = self.scraper.name
        # old files have no min/max experience columns: work them out from the description
        blank = df["min_experience"].astype(str).str.strip() == ""
        if blank.any():
            parsed = df.loc[blank, "description"].apply(parse_experience)
            df.loc[blank, "min_experience"] = [p[0] for p in parsed]
            df.loc[blank, "max_experience"] = [p[1] for p in parsed]
        return df[COLUMNS]

    def _write(self, df):
        try:
            df.to_csv(self.path, index=False, encoding="utf-8-sig")
        except PermissionError:
            raise SystemExit(f"Close {self.path} in Excel first, then run again.")

    def prepare(self):
        """Load old file, upgrade it to the common format, drop duplicates."""
        df = self._read()
        df["description"] = df["description"].apply(clean_text)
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
        df = dedupe(self._read(), self.scraper.key)
        self._write(df)
        return df


# ========================== 4. SCRAPER CLASSES ===========================
class Scraper:
    """Base class. A scraper only has to implement run(done, emit)."""
    name = ""             # used for the source column and the CSV file name
    key = "job_id"        # column that uniquely identifies a job (for resume / dedupe)
    days_back = None      # date filter (set from config.DAYS_BACK in run_one)
    headless = HEADLESS
    server_search = True  # True = the site can search by keyword itself (run once per keyword)

    def run(self, done, emit, keyword=None):
        raise NotImplementedError

    def bump(self, reason):
        """Count a skipped job (printed as one summary line, not one line per job)."""
        stats = self.__dict__.setdefault("stats", {})
        stats[reason] = stats.get(reason, 0) + 1

    def is_complete(self, row):
        """Is this saved row good enough to skip next time?"""
        return bool(row.get("description"))

    def accept(self, row):
        """Keyword, exclude, date, city and experience filters - same for every site."""
        hit = find_keyword(row["title"], row["skills"],
                           row["description"] if MATCH_DESCRIPTION else "")
        if hit is None:
            self.bump("no keyword match")
            return False
        if is_excluded(row["title"]):
            self.bump("excluded keyword")
            return False
        row["keyword"] = hit
        if not is_recent(row["posted_date"], self.days_back):
            self.bump(f"older than {self.days_back} days")
            return False
        if not matches_city(row["location"]):
            self.bump("other city")
            return False
        if not experience_ok(row["min_experience"]):
            self.bump("needs more experience")
            return False
        return True


# ------------------------------ Capgemini -------------------------------
class CapgeminiScraper(Scraper):
    name = "capgemini"
    key = "job_id"

    def __init__(self, cfg=CAPGEMINI):
        self.cfg = cfg
        self.keyword = None
        self.headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}

    @staticmethod
    def pick(job, words, exclude=()):
        """First non-empty value whose key name contains one of the words."""
        for k, v in job.items():
            kl = k.lower()
            if any(w in kl for w in words) and not any(x in kl for x in exclude) and v:
                return v
        return None

    def fetch_page(self, page):
        for attempt in range(1, RETRIES + 1):
            r = None
            try:
                params = {"country_code": self.cfg["country"],
                          "size": self.cfg["page_size"], "page": page}
                if self.keyword and self.cfg.get("search_param"):
                    params[self.cfg["search_param"]] = self.keyword
                r = requests.get(self.cfg["api_url"], params=params,
                                 headers=self.headers, timeout=30)
                if r.status_code == 200:
                    return r.json()
                print(f"  Capgemini page {page}: status {r.status_code}, retry {attempt}")
            except ValueError:
                print(f"  Capgemini page {page}: not JSON -> {r.text[:150]!r}, retry {attempt}")
            except requests.RequestException as e:
                print(f"  Capgemini page {page}: {e}, retry {attempt}")
            time.sleep(3 * attempt)
        return None

    def to_row(self, job):
        desc = job.get("description_stripped") or ""
        if not desc and job.get("description"):
            desc = BeautifulSoup(job["description"], "html.parser").get_text("\n")
        loc = job.get("location") or self.pick(job, ("location", "city"), exclude=("country",))
        if isinstance(loc, list):
            loc = ", ".join(str(x) for x in loc)
        link = (self.pick(job, ("apply",), exclude=("count",)) or self.pick(job, ("url", "link")))
        posted = self.pick(job, ("updated", "update", "modified")) or job.get("indexed_at")
        return make_row(self.name, job_id=job.get("id"), title=job.get("title"), location=loc,
                        posted_date=posted, job_link=link, description=clean_text(desc))

    def run(self, done, emit, keyword=None):
        self.keyword = keyword
        max_pages = self.cfg.get("max_pages")
        page, total, seen_rows = 1, None, 0
        while True:
            payload = self.fetch_page(page)
            if payload is None:
                print(f"  Page {page} failed - keeping what was saved so far.")
                break
            if total is None:
                total = payload.get("count")
                print(f"  Capgemini total jobs: {total}")
            jobs = payload.get("data") or []
            if not jobs:
                break
            for job in jobs:
                row = self.to_row(job)
                if row["job_id"] in done or not self.accept(row):
                    continue
                emit(row)
            seen_rows += len(jobs)
            print(f"  Page {page}: {len(jobs)} jobs ({seen_rows} seen)")
            if total and seen_rows >= total:
                break
            if max_pages and page >= max_pages:
                print(f"  Reached max_pages ({max_pages}).")
                break
            page += 1
            time.sleep(1.5)


# ------------------- PwC + Hexaware (listing-page sites) ----------------
class ListingScraper(Scraper):
    """
    Shared logic for sites with a search-results page + one page per job:
      1. collect_job_links()  - walk result pages (?from=0,10,20...) and gather job URLs
      2. parse_job()          - open each job, call extract() (site specific), apply filters
    Subclasses only implement extract().
    """
    key = "job_link"
    job_link_selector = "a[href*='/job/']"
    search_param = None   # URL parameter that carries the keyword (set per site)

    def __init__(self, cfg):
        self.cfg = cfg
        self.keyword = None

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

    def collect_job_links(self, page):
        links = {}
        for page_no in range(self.cfg["max_pages"]):
            url = self.page_url(page_no)
            if not safe_goto(page, url):
                print(f"  Could not open {url} - stopping.")
                break
            if page_no == 0:
                dismiss_cookie_banner(page)
            try:
                page.wait_for_selector(self.job_link_selector, timeout=15000)
            except PWTimeout:
                print("  No job links on this page - reached the end.")
                break
            before = len(links)
            for a in page.locator(self.job_link_selector).all():
                href = a.get_attribute("href")
                if href:
                    links[self.clean_url(href, page)] = True
            print(f"  Results page {page_no + 1}: {len(links)} unique links so far")
            if len(links) == before:          # nothing new -> last page
                break
            pause()
        return list(links)

    # -- step 2: one job --
    def extract(self, page, url):
        """Return dict with: job_id, title, location, countries, description, posted."""
        raise NotImplementedError

    def parse_job(self, page, url):
        f = self.extract(page, url)
        if f is None:
            return None
        if COUNTRY_ONLY and not is_country(f["countries"], f["location"]):
            self.bump(f"not {COUNTRY}")
            return None
        row = make_row(self.name, job_id=f["job_id"], title=f["title"], location=f["location"],
                       posted_date=f["posted"], job_link=url, description=f["description"])
        return row if self.accept(row) else None

    def run(self, done, emit, keyword=None):
        self.keyword = keyword
        with browser_page(self.headless) as (ctx, page):
            links = [l for l in self.collect_job_links(page) if l not in done]
            print(f"  {len(links)} new jobs to scrape")
            for i, url in enumerate(links, 1):
                try:
                    row = self.parse_job(page, url)
                except Exception as e:        # one bad page must not kill the run
                    print(f"  [skip] {url} -> {e}")
                    continue
                if row:
                    emit(row)
                    print(f"  [{i}/{len(links)}] {row['job_id']} - {row['title']} | "
                          f"{row['location']} | {row['posted_date']}")
                pause()


class PwCScraper(ListingScraper):
    name = "pwc"
    search_param = "keywords"

    def __init__(self, cfg=PWC):
        super().__init__(cfg)

    def extract(self, page, url):
        if not safe_goto(page, url):
            return None
        dismiss_cookie_banner(page)
        soup = BeautifulSoup(page.content(), "html.parser")
        data = get_jobposting_jsonld(soup)

        ident = data.get("identifier")
        job_id = (ident.get("value") if isinstance(ident, dict) else ident) or ""
        if not job_id:
            m = re.search(r"/job/([^/?#]+)", url)
            job_id = m.group(1) if m else ""

        h1 = soup.find("h1")
        title = data.get("title") or (h1.get_text(strip=True) if h1 else "")
        location, countries = jsonld_location(data)

        if data.get("description"):
            description = clean_text(data["description"])
        else:
            description = clean_text((soup.find("main") or soup).get_text("\n", strip=True))

        return {"job_id": job_id, "title": title, "location": location, "countries": countries,
                "description": description, "posted": (data.get("datePosted") or "")[:10]}


class HexawareScraper(ListingScraper):
    """Hexaware uses Oracle Cloud HCM: the REST API has the data, JSON-LD is only a fallback."""
    name = "hexaware"
    search_param = "keyword"

    def __init__(self, cfg=HEXAWARE):
        super().__init__(cfg)
        u = urlparse(cfg["search_url"])
        self.origin = f"{u.scheme}://{u.netloc}"
        m = re.search(r"/sites/([^/]+)", u.path)
        self.site_number = m.group(1) if m else "CX_1"

    def is_complete(self, row):
        # rows saved earlier with blank Location / Posted Date are scraped again
        return bool(row.get("description") and row.get("location") and row.get("posted_date"))

    def fetch_api(self, page, job_id):
        if not job_id:
            return {}
        url = (f"{self.origin}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
               f"?expand=all&onlyData=true"
               f"&finder=ById;Id=%22{job_id}%22,siteNumber={self.site_number}")
        for attempt in range(1, RETRIES + 1):
            try:
                r = page.request.get(url, headers={"Accept": "application/json"}, timeout=30000)
                if r.ok:
                    items = r.json().get("items") or []
                    if items:
                        return items[0]
                else:
                    print(f"  [api {r.status}] job {job_id}, attempt {attempt}")
            except Exception as e:
                print(f"  [api error] job {job_id}, attempt {attempt}: {str(e)[:80]}")
            time.sleep(2 * attempt)
        return {}

    @staticmethod
    def api_locations(api):
        places, countries = [], []

        def add(name, country=None):
            name = (name or "").strip()
            if name and name not in places:
                places.append(name)
            if country:
                countries.append(country)

        add(api.get("PrimaryLocation"), api.get("PrimaryLocationCountry"))
        for key in ("secondaryLocations", "otherWorkLocations", "workLocation"):
            extra = api.get(key) or []
            for e in (extra if isinstance(extra, list) else [extra]):
                if isinstance(e, dict):
                    add(e.get("Name") or e.get("LocationName") or e.get("TownOrCity"),
                        e.get("Country") or e.get("CountryCode"))
        return " | ".join(places), countries

    @staticmethod
    def api_description(api):
        chunks = []
        for key in ("ExternalDescriptionStr", "ExternalResponsibilitiesStr",
                    "ExternalQualificationsStr", "CorporateDescriptionStr"):
            if api.get(key):
                chunks.append(clean_text(api[key]))
        return " ".join(chunks)

    def extract(self, page, url):
        m = re.search(r"/job/([^/?#]+)", url)
        job_id = m.group(1) if m else ""
        api = self.fetch_api(page, job_id)

        if not safe_goto(page, url):
            return None
        dismiss_cookie_banner(page)
        soup = BeautifulSoup(page.content(), "html.parser")
        data = get_jobposting_jsonld(soup)        # usually empty on this site
        if not api and not data:
            print(f"  [warn] no API data and no JSON-LD for {url}")

        h1 = soup.find("h1")
        title = api.get("Title") or data.get("title") or (h1.get_text(strip=True) if h1 else "")

        location, countries = self.api_locations(api)
        if not location:
            location, countries = jsonld_location(data)

        description = self.api_description(api)
        if not description and data.get("description"):
            description = clean_text(data["description"])
        if not description:
            description = clean_text((soup.find("main") or soup).get_text("\n", strip=True))

        posted = (api.get("ExternalPostedStartDate") or api.get("PostedDate")
                  or data.get("datePosted") or "")[:10]
        if not location or not posted:
            print(f"  [warn] job {job_id}: location='{location}' posted='{posted}' "
                  f"| api keys: {sorted(api.keys())[:15]}")

        return {"job_id": job_id, "title": title, "location": location, "countries": countries,
                "description": description, "posted": posted}


# -------------------------------- eClerx --------------------------------
class EclerxScraper(Scraper):
    """
    Oracle HCM REST API (plain requests):
      1. list every opening (findReqs finder, newest first; the site's keyword search is used)
      2. keep only wanted cities / dates, then open each job's detail record
      3. build the row (skills + experience are worked out from the description text)
    """
    name = "eclerx"
    key = "job_id"

    def __init__(self, cfg=ECLERX):
        self.cfg = cfg
        self.api = f"{cfg['host']}/hcmRestApi/resources/latest"
        self.headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}

    # ---- small helpers ----
    @staticmethod
    def first(d, *keys):
        for k in keys:
            v = d.get(k)
            if v not in (None, "", [], {}):
                return v
        return ""

    @staticmethod
    def parse_date(text):
        if not text:
            return None
        m = re.search(r"\d{4}-\d{2}-\d{2}", str(text))
        if m:
            return datetime.strptime(m.group(), "%Y-%m-%d")
        for fmt in ("%d-%b-%Y", "%b %d, %Y", "%d/%m/%Y", "%m/%d/%Y"):
            try:
                return datetime.strptime(str(text).strip(), fmt)
            except ValueError:
                pass
        return None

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
        return [c for c, words in self.cfg["cities"].items() if any(w in low for w in words)]

    def listing_locations(self, j):
        parts = [str(self.first(j, "PrimaryLocation", "Location"))]
        for sec in j.get("secondaryLocations") or []:
            parts.append(str(self.first(sec, "Name", "LocationName", "PrimaryLocation")))
        return " | ".join(p for p in parts if p)

    # ---- API ----
    def get_json(self, url, params, retries=4):
        last = None
        for attempt in range(retries):
            try:
                r = requests.get(url, params=params, headers=self.headers, timeout=60)
                if r.status_code == 200:
                    return r.json()
                last = f"HTTP {r.status_code}: {r.text[:200]}"
            except (requests.RequestException, ValueError) as e:
                last = str(e)
            time.sleep(2 * (attempt + 1))
        raise RuntimeError(last)

    def list_page(self, offset, keyword):
        parts = [f"siteNumber={self.cfg['site']}"]
        kw = (keyword or "").replace('"', " ").replace(",", " ").strip()
        if kw:
            parts.append(f'keyword="{kw}"')
        parts += [f"limit={self.cfg['page_size']}", f"offset={offset}", "sortBy=POSTING_DATES_DESC"]
        params = {"onlyData": "true", "finder": "findReqs;" + ",".join(parts),
                  "expand": "requisitionList.secondaryLocations"}
        url = f"{self.api}/recruitingCEJobRequisitions"
        try:
            return self.get_json(url, params)
        except RuntimeError:
            params.pop("expand")                    # some tenants reject the expand
            return self.get_json(url, params)

    def fetch_all_listings(self, keyword):
        """Walk every page. Next offset = jobs actually received, so a short page skips nothing."""
        jobs, seen, offset, total, pages = [], set(), 0, None, 0
        max_pages = self.cfg.get("max_pages")
        while True:
            try:
                data = self.list_page(offset, keyword)
            except RuntimeError as e:
                if offset == 0 and keyword:         # keyword search rejected -> list everything
                    print(f"  keyword search failed ({str(e)[:80]}); listing all jobs instead")
                    keyword = None
                    continue
                print(f"  [warn] list page at offset {offset} failed ({str(e)[:80]}); "
                      f"using the {len(jobs)} jobs received so far")
                break
            pages += 1
            item = (data.get("items") or [{}])[0]
            batch = item.get("requisitionList") or []
            if total is None:
                total = item.get("TotalJobsCount", len(batch))
            for j in batch:
                jid = str(self.first(j, "Id", "RequisitionId"))
                if jid not in seen:
                    seen.add(jid)
                    jobs.append(j)
            print(f"  fetched {len(jobs)} / {total}")
            if not batch:
                break
            offset += len(batch)
            if offset >= (total or 0):
                break
            if max_pages and pages >= max_pages:
                print(f"  Reached max_pages ({max_pages}).")
                break
            time.sleep(0.5)
        return jobs

    def fetch_detail(self, job_id):
        params = {"onlyData": "true", "expand": "all",
                  "finder": f'ById;Id="{job_id}",siteNumber={self.cfg["site"]}'}
        data = self.get_json(f"{self.api}/recruitingCEJobRequisitionDetails", params)
        items = data.get("items") or []
        return items[0] if items else {}

    # ---- main ----
    def run(self, done, emit, keyword=None):
        cfg = self.cfg
        listings = self.fetch_all_listings(keyword)
        cutoff = datetime.now() - timedelta(days=self.days_back) if self.days_back else None

        # cheap filters first (city, date, already saved) - no detail request needed
        candidates = []
        for j in listings:
            job_id = str(self.first(j, "Id", "RequisitionId"))
            if job_id in done:
                continue
            loc = self.listing_locations(j)
            if cfg["cities"]:
                if not self.match_cities(loc):
                    self.bump("other city")
                    continue
            elif COUNTRY_ONLY and not is_country([], loc):
                self.bump(f"not {COUNTRY}")
                continue
            posted = self.parse_date(self.first(j, "PostedDate", "PostingStartDate"))
            if cutoff and posted and posted < cutoff:
                self.bump(f"older than {self.days_back} days")
                continue
            candidates.append((job_id, j, loc, posted))
        print(f"  {len(candidates)} jobs to open for details")

        for n, (job_id, j, loc, posted) in enumerate(candidates, 1):
            title = str(self.first(j, "Title", "Name"))
            try:
                d = self.fetch_detail(job_id)
            except RuntimeError as e:
                print(f"  [{n}/{len(candidates)}] detail error for {job_id} {title}: {str(e)[:80]}")
                d = {}
            desc = self.html_to_text(self.first(d, "ExternalDescriptionStr", "Description",
                                                "ShortDescriptionStr")
                                     or self.first(j, "ShortDescriptionStr"))
            qual = self.html_to_text(self.first(d, "ExternalQualificationsStr", "Qualifications"))
            resp = self.html_to_text(self.first(d, "ExternalResponsibilitiesStr", "Responsibilities"))
            skills = self.html_to_text(self.first(d, "Skills", "RequiredSkills"))
            for section in (desc, qual, resp):          # search each section on its own
                if skills:
                    break
                skills = self.find_skills(section)
            if not posted:
                posted = self.parse_date(self.first(d, "ExternalPostedStartDate", "PostedDate"))

            row = make_row(self.name, job_id=job_id, title=title, location=loc,
                           experience_text=self.find_experience(qual, desc, resp, title),
                           skills=skills,
                           posted_date=posted.strftime("%Y-%m-%d") if posted else "",
                           job_link=f"{cfg['host']}/hcmUI/CandidateExperience/en/sites/"
                                    f"{cfg['site']}/job/{job_id}",
                           description=clean_text(" ".join(x for x in (desc, resp, qual) if x)))
            if self.accept(row):
                emit(row)
                print(f"  [{n}/{len(candidates)}] {title[:42]:43} {loc[:24]:25} {row['posted_date']}")
            time.sleep(cfg["delay"])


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
      1. read list pages newest-first (the site's own ?q= search handles the keyword)
         and stop once jobs are older than days_back
      2. open each job page for ID, location, skills, experience, description
    """
    name = "birlasoft"
    key = "job_link"            # known before opening the job, so finished jobs are skipped fast

    def __init__(self, cfg=BIRLASOFT):
        self.cfg = cfg
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})

    # ---- download ----
    def get_html(self, url, tries=4, timeout=60):
        """The server is sometimes slow, so retry on timeouts / connection errors."""
        for attempt in range(1, tries + 1):
            try:
                response = self.session.get(url, timeout=timeout)
                response.raise_for_status()
                return response.text
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                if attempt == tries:
                    raise
                wait = 5 * attempt
                print(f"    slow/failed ({type(e).__name__}), retry {attempt}/{tries - 1} in {wait}s ...")
                time.sleep(wait)

    # ---- list page ----
    @staticmethod
    def parse_date(text):
        """'Oct 25, 2026' -> date (None if not found)."""
        m = re.search(r"([A-Za-z]{3})[a-z]*\.? (\d{1,2}), (\d{4})", text)
        if not m:
            return None
        try:
            return datetime.strptime(" ".join(m.groups()), "%b %d %Y").date()
        except ValueError:
            return None

    def list_page_jobs(self, page_html):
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
            jobs.append({
                "title": link.get_text(strip=True),
                "url": url,
                "location": loc.get_text(strip=True) if loc else "",
                "posted": self.parse_date(row.get_text(" ", strip=True)),
            })
        return jobs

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

    def job_details(self, url):
        soup = BeautifulSoup(self.get_html(url), "html.parser")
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

        skills = self.find_skills(description)
        cut = description.find("Skills with M/O flag")      # drop the long skills list at the bottom
        if cut != -1:
            description = description[:cut]
        description = " ".join(description.split())

        return {"job_id": after("Requisition ID:"), "location": after("Location:"),
                "skills": skills, "experience": self.find_experience(description),
                "description": description}

    # ---- main ----
    def run(self, done, emit, keyword=None):
        cfg = self.cfg
        cutoff = date.today() - timedelta(days=self.days_back) if self.days_back else None

        # Step 1: list pages (newest first) until jobs get too old
        wanted, stop = [], False
        for page_no in range(cfg["max_pages"]):
            offset = page_no * cfg["page_size"]
            base = cfg["list_url"] if offset == 0 else f"{cfg['list_url']}{offset}/"
            url = base + "?" + urlencode({"q": keyword or "", "sortColumn": "referencedate",
                                          "sortDirection": "desc"})
            try:
                page_jobs = self.list_page_jobs(self.get_html(url))
            except Exception as e:
                print(f"  could not load list page {page_no + 1} ({e}). "
                      f"Continuing with the {len(wanted)} jobs found so far.")
                break
            print(f"  list page {page_no + 1}: {len(page_jobs)} jobs")
            if not page_jobs:
                break
            for job in page_jobs:
                if cutoff and job["posted"] and job["posted"] < cutoff:
                    stop = True            # list is newest-first, so everything after is older
                    break
                if job["url"] not in done:
                    wanted.append(job)
            if stop:
                break
            time.sleep(cfg["delay"])
        print(f"  {len(wanted)} new jobs to open for details")

        # Step 2: each job page
        for i, job in enumerate(wanted, 1):
            try:
                d = self.job_details(job["url"])
            except Exception as e:
                print(f"  [skip] {job['url']} -> {e}")
                continue
            location = d["location"] or job["location"]
            if COUNTRY_ONLY and COUNTRY.upper() not in location.upper():
                self.bump(f"not {COUNTRY}")
                continue
            job_id = d["job_id"] or (re.search(r"/(\d+)/?$", job["url"]) or [None, ""])[1]
            row = make_row(self.name, job_id=job_id, title=job["title"], location=location,
                           experience_text=d["experience"], skills=d["skills"],
                           posted_date=job["posted"] or "", job_link=job["url"],
                           description=d["description"])
            if self.accept(row):
                emit(row)
                print(f"  [{i}/{len(wanted)}] {row['title']}")
            time.sleep(cfg["delay"])


# ============================== 5. DATABASE ==============================
class Database:
    """
    SQLite database. Same rows as the CSV files.
    PRIMARY KEY (source, job_id): saving the same job again updates it, never duplicates it.
    """
    INT_COLS = ("min_experience", "max_experience")

    def __init__(self, path=DB_PATH, table=DB_TABLE):
        self.path = path
        self.table = table
        self.conn = sqlite3.connect(path)
        col_defs = ", ".join(f"{c} {'INTEGER' if c in self.INT_COLS else 'TEXT'}" for c in COLUMNS)
        self.conn.execute(f"CREATE TABLE IF NOT EXISTS {table} ({col_defs}, "
                          f"PRIMARY KEY (source, job_id))")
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
    """One site: resume -> search each keyword -> save every row to CSV + SQL -> dedupe."""
    scraper = SCRAPERS[name]()
    scraper.days_back = days                    # DAYS_BACK from config.py
    store = Store(scraper)
    old = store.prepare()
    db.upsert(old.to_dict("records"))           # make sure SQL has everything the CSV has
    done = store.done_keys()
    print(f"\n===== {name.upper()} =====  ({len(done)} jobs already saved)")

    count = {"new": 0}

    def emit(row):
        store.append(row)                       # CSV
        db.upsert([row])                        # SQL
        done.add(row[scraper.key])
        count["new"] += 1
        if limit and count["new"] >= limit:
            raise LimitReached()

    # sites with their own search run once per keyword; a scraper with server_search=False runs once
    terms = keywords if scraper.server_search else [None]
    try:
        for term in terms:
            print(f"  --- searching: {term or ', '.join(keywords)} ---")
            scraper.run(done, emit, term)
    except LimitReached:
        print(f"  Reached the limit of {limit} new jobs, stopping this site.")
    except Exception as e:                      # one site failing must not stop the others
        print(f"  [{name} failed] {type(e).__name__}: {e}")
    finally:
        df = store.finalize()
    stats = scraper.__dict__.get("stats", {})
    if stats:
        print("  skipped: " + ", ".join(f"{n} {why}" for why, n in stats.items()))
    print(f"  {name}: {count['new']} new rows, {len(df)} total -> {store.path}")
    return count["new"]


def merge_all(names):
    frames = []
    for name in names:
        path = out_path(f"{name}_jobs.csv")
        if os.path.exists(path):
            frames.append(pd.read_csv(path, dtype=str, encoding="utf-8-sig").fillna(""))
    if not frames:
        print("Nothing to merge.")
        return
    merged_path = out_path(MERGED_CSV)
    merged = pd.concat(frames, ignore_index=True)[COLUMNS]
    merged = merged.drop_duplicates(subset=["source", "job_id"], keep="last")
    try:
        merged.to_csv(merged_path, index=False, encoding="utf-8-sig")
    except PermissionError:
        raise SystemExit(f"Close {merged_path} in Excel first, then run again.")
    print(f"\nMerged {len(merged)} jobs -> {merged_path}")
    print(merged["source"].value_counts().to_string())


# Names accepted by the optional -c flag (spaces/case/dashes are ignored)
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
    SELECTED_COMPANIES (list, or a "pwc, eclerx" string) -> (internal names, unknown names).
    "all" anywhere in the list selects every company. Duplicates are removed, order kept.
    """
    items = value.split(",") if isinstance(value, str) else (value or [])
    names, unknown = [], []
    for item in items:
        text = str(item).strip()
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


def check_config():
    """Stop with a clear message if config.py has a mistake."""
    errors = []
    if not isinstance(SELECTED_COMPANIES, (list, tuple, str)):
        errors.append('SELECTED_COMPANIES must be a list, e.g. ["capgemini", "eclerx"].')
    else:
        names, unknown = to_company_list(SELECTED_COMPANIES)
        if unknown:
            errors.append(f"SELECTED_COMPANIES has unknown names {unknown}. "
                          f"Use: {', '.join(SCRAPERS)} or all")
        elif not names:
            errors.append("SELECTED_COMPANIES is empty. Add at least one company, "
                          'e.g. ["capgemini"].')
    if not to_keyword_list(CONFIG_KEYWORDS):
        errors.append("KEYWORDS is empty. Add at least one job role, e.g. ['data engineer'].")
    if DAYS_BACK is not None and (not isinstance(DAYS_BACK, int) or DAYS_BACK < 0):
        errors.append("DAYS_BACK must be a whole number like 7 or 30, or None for all jobs.")
    if MY_EXPERIENCE_YEARS is not None and not isinstance(MY_EXPERIENCE_YEARS, (int, float)):
        errors.append("MY_EXPERIENCE_YEARS must be a number like 3, or None.")
    if MAX_JOBS_PER_COMPANY is not None and (not isinstance(MAX_JOBS_PER_COMPANY, int)
                                             or MAX_JOBS_PER_COMPANY < 1):
        errors.append("MAX_JOBS_PER_COMPANY must be a whole number like 5, or None.")
    if CITIES is not None and not isinstance(CITIES, dict):
        errors.append('CITIES must be None or a dict like {"Chennai": ["chennai"]}.')
    if MIN_DELAY > MAX_DELAY:
        errors.append("MIN_DELAY must not be bigger than MAX_DELAY.")
    if errors:
        raise SystemExit("Please fix config.py:\n  - " + "\n  - ".join(errors))


def main():
    # Optional one-off overrides. With no flags, everything comes from config.py.
    ap = argparse.ArgumentParser(description="Scrape jobs. All settings are in config.py.")
    ap.add_argument("-c", "--company", help="override SELECTED_COMPANIES, e.g. pwc or 'pwc, eclerx' or all")
    ap.add_argument("-k", "--keyword", help='override KEYWORDS, e.g. "data engineer, python"')
    ap.add_argument("-d", "--days", type=int, default=None, help="override DAYS_BACK (0 = all)")
    ap.add_argument("--limit", type=int, default=None, help="override MAX_JOBS_PER_COMPANY")
    args = ap.parse_args()

    check_config()
    if OUTPUT_DIR:
        os.makedirs(OUTPUT_DIR, exist_ok=True)

    # 1. companies
    if args.company:
        names, unknown = to_company_list(args.company)
        if unknown:
            ap.error(f"unknown company {unknown}. Choose: {', '.join(SCRAPERS)} or all")
    else:
        names, _ = to_company_list(SELECTED_COMPANIES)    # only these run, others are skipped
    if not names:
        raise SystemExit("No company selected. Add at least one name to SELECTED_COMPANIES "
                         "in config.py.")
    skipped = [n for n in SCRAPERS if n not in names]

    # 2. keywords
    KEYWORDS[:] = to_keyword_list(args.keyword) if args.keyword else to_keyword_list(CONFIG_KEYWORDS)

    # 3. days back
    days = args.days if args.days is not None else DAYS_BACK
    days = days or None                         # 0 / None = no date limit

    # 4. limit
    limit = args.limit if args.limit is not None else MAX_JOBS_PER_COMPANY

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

    # 5. run the chosen scrapers; every job goes to CSV (and SQL if switched on)
    db = Database(out_path(DB_PATH), DB_TABLE) if SAVE_TO_SQL else NoDatabase()
    try:
        total = sum(run_one(name, KEYWORDS, db, limit, days) for name in names)

        if total == 0:                      # nothing found: maybe a typo? offer a fix
            fixed = suggest_keywords()
            if [f.lower() for f in fixed] != [k.lower() for k in KEYWORDS]:
                print(f"\nNo jobs matched. Did you mean: {', '.join(fixed)} ?")
                if AUTO_RETRY_WITH_SUGGESTION:
                    print("Searching again with the corrected keywords "
                          "(AUTO_RETRY_WITH_SUGGESTION = True).")
                    KEYWORDS[:] = fixed
                    total = sum(run_one(name, KEYWORDS, db, limit, days) for name in names)
                else:
                    print("Update KEYWORDS in config.py if this is what you meant.")
            if total == 0:
                print("\nStill 0 jobs. Try a shorter keyword (e.g. 'data' or 'python'), or "
                      "check the 'skipped:' lines above to see why jobs were dropped.")
        merge_all(list(SCRAPERS))
        if SAVE_TO_SQL:
            print(f"SQL database: {out_path(DB_PATH)} (table '{DB_TABLE}') "
                  f"now has {db.count()} jobs")
    finally:
        db.close()


if __name__ == "__main__":
    main()