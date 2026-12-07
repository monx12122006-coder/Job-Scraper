"""
Combined India job scraper  ->  Capgemini + Hexaware + PwC + Tech Mahindra
===========================================================================
One file, one common set of columns, one merged output.

Output files (created next to this script):
    capgemini_jobs.csv, hexaware_jobs.csv, pwc_jobs.csv, techmahindra_jobs.csv
    all_jobs.csv            <- all four merged (this is the one to load into SQL)

Common columns:
    source, keyword, job_id, title, location, min_experience, max_experience,
    skills, posted_date, job_link, description

Setup (run once):
    pip install playwright beautifulsoup4 pandas requests
    playwright install chromium

This is ONE standalone file - the old per-company scripts are not needed any more.

Run (it asks you for the company and the job role):
    python job_scraper.py
        Company (PwC / Tech Mahindra / Capgemini / Hexaware / all): pwc
        Job role / keyword: data engineer

Or skip the questions:
    python job_scraper.py -c pwc -k "data engineer"
    python job_scraper.py -c "tech mahindra" -k "python, java"    # several keywords
    python job_scraper.py -c capgemini -k "data engineer" --limit 5   # quick test
Only the company you choose is scraped ("all" runs all four).

Every matching job is saved to BOTH:
    * CSV  -> <site>_jobs.csv and all_jobs.csv
    * SQL  -> jobs.db (SQLite), table "jobs"

Re-running is safe: jobs already saved are skipped (resume support).

How the file is organised
    1. CONFIG          - everything you may want to change
    2. HELPERS         - small shared functions (cleaning, dates, experience, browser)
    3. Store           - reads / appends / dedupes one CSV per site
    4. Scraper classes - one class per website (each one only has to implement run())
    5. main()          - runs the chosen scrapers, then merges everything
"""

import argparse
import hashlib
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

# =============================== 1. CONFIG ===============================
# ---- search / filters (the keyword itself is typed when you run the program) ----
KEYWORDS = []                    # filled at runtime from your input - do not edit here
MATCH_DESCRIPTION = True         # also look for the keyword inside the job description
KEEP_IF_NO_DATE = True           # keep jobs whose posted date is unknown
INDIA_ONLY = True                # drop PwC / Hexaware jobs whose country is not India

# ---- browser / politeness ----
HEADLESS = True                  # False = watch the browser (useful for debugging)
MIN_DELAY, MAX_DELAY = 1.5, 3.5  # random pause between requests (seconds)
RETRIES = 3
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# ---- output ----
MERGED_CSV = "all_jobs.csv"
DB_PATH = "jobs.db"              # SQLite database file (created automatically)
DB_TABLE = "jobs"
COLUMNS = ["source", "keyword", "job_id", "title", "location", "min_experience", "max_experience",
           "skills", "posted_date", "job_link", "description"]

# ---- per-site settings ----
CAPGEMINI = {
    "api_url": "https://www.capgemini.com/wp-json/macs/v1/jobs",
    "country": "in-en",
    "page_size": 11,
    "search_param": "search",    # API parameter for the keyword (None = fetch all, filter locally)
}
PWC = {
    # If the site ignores "qcountry", set Country = India on the site, copy the
    # address-bar URL and paste it here.
    "search_url": "https://jobs-ta.pwc.com/global/en/search-results?qcountry=India",
    "days_back": 30,             # None = no date filter
    "page_size": 10,
    "max_pages": 5,
}
HEXAWARE = {
    "search_url": ("https://fa-etqo-saasfaprod1.fa.ocs.oraclecloud.com/hcmUI/CandidateExperience"
                   "/en/sites/CX_1/jobs?location=India&locationId=300000000446279"
                   "&locationLevel=country&mode=location"),
    "days_back": 30,
    "page_size": 10,
    "max_pages": 5,
}
TECHMAHINDRA = {
    "start_urls": [
        "https://careers.techmahindra.com/",                         # home: recent jobs
        "https://careers.techmahindra.com/CurrentOpportunity.aspx",  # IT full list
    ],
    "detail_url": "https://careers.techmahindra.com/JobDetails.aspx",
    "fetch_details": True,       # open each job to get the Job Summary (slow but complete)
    "max_pages": 300,
    "headless": False,           # this site worked only with a visible browser before
}
# ========================================================================


# =============================== 2. HELPERS =============================
class LimitReached(Exception):
    """Raised by emit() when --limit new jobs have been collected."""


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


def is_india(countries, location_text):
    """True if the job is in India. Unknown location -> keep it (cannot tell)."""
    codes = {str(c).strip().lower() for c in countries if c}
    if codes:
        return bool(codes & {"in", "ind", "india"})
    return (not location_text) or "india" in location_text.lower()


def keyword_pattern(kw):
    """'data engineer' -> regex that matches 'Data Engineer(s)' as whole words."""
    words = r"\s+".join(re.escape(w) for w in kw.split())
    return re.compile(r"(?<!\w)" + words + r"s?(?!\w)", re.I)


def find_keyword(title="", skills="", description=""):
    """
    Return the first typed keyword found in the job text, or None if nothing matches.
    No keywords typed at all -> everything matches (returns "").
    """
    if not KEYWORDS:
        return ""
    text = " ".join([title or "", skills or "", description or ""])
    for kw in KEYWORDS:
        if keyword_pattern(kw).search(text):
            return kw
    return None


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
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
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
    "Skills": "skills",
    "description_stripped": "description", "update_date": "posted_date",
    "apply_job_link": "job_link", "apply_link": "job_link", "summary": "description",
    "experience": "experience_text",
}


class Store:
    """One CSV per site. Rows are appended as they are scraped, so a crash loses nothing."""

    def __init__(self, scraper):
        self.scraper = scraper
        self.path = f"{scraper.name}_jobs.csv"

    def _read(self):
        if not os.path.exists(self.path):
            return pd.DataFrame(columns=COLUMNS)
        df = pd.read_csv(self.path, dtype=str, encoding="utf-8-sig").fillna("")
        df = df.rename(columns=LEGACY_COLUMNS)
        df = df.loc[:, ~df.columns.duplicated()]
        if "experience_text" in df.columns and "min_experience" not in df.columns:
            parsed = df["experience_text"].apply(parse_experience)     # old Tech Mahindra file
            df["min_experience"] = [p[0] for p in parsed]
            df["max_experience"] = [p[1] for p in parsed]
        for col in COLUMNS:
            if col not in df.columns:
                df[col] = ""
        df["source"] = self.scraper.name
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
        df = df.drop_duplicates(subset=self.scraper.key, keep="last")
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
        df = self._read().drop_duplicates(subset=self.scraper.key, keep="last")
        self._write(df)
        return df


# ========================== 4. SCRAPER CLASSES ===========================
class Scraper:
    """Base class. A scraper only has to implement run(done, emit)."""
    name = ""             # used for the source column and the CSV file name
    key = "job_id"        # column that uniquely identifies a job (for resume / dedupe)
    days_back = None      # date filter (None = off)
    headless = HEADLESS
    server_search = True  # True = the site can search by keyword itself (run once per keyword)

    def run(self, done, emit, keyword=None):
        raise NotImplementedError

    def is_complete(self, row):
        """Is this saved row good enough to skip next time?"""
        return bool(row.get("description"))

    def accept(self, row):
        """Keyword + date filters, same for every site. Also records which keyword matched."""
        hit = find_keyword(row["title"], row["skills"],
                           row["description"] if MATCH_DESCRIPTION else "")
        if hit is None:
            print(f"  [skip - no keyword match] {row['title']}")
            return False
        row["keyword"] = hit
        if not is_recent(row["posted_date"], self.days_back):
            print(f"  [skip - older than {self.days_back} days] {row['posted_date']}")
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
        self.days_back = cfg.get("days_back")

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
        if INDIA_ONLY and not is_india(f["countries"], f["location"]):
            print(f"  [skip - not India] {f['location']}")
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


# ---------------------------- Tech Mahindra -----------------------------
JS_CARDS = r"""
() => {
  const ok = el => { const t = el.innerText || ''; return /Skill/i.test(t) && /Experience/i.test(t) && /Location/i.test(t); };
  const sel = 'td, div, li, article';
  const all = [...document.querySelectorAll(sel)].filter(ok);
  const cards = all.filter(el => ![...el.querySelectorAll(sel)].some(ok));
  return cards.map(el => {
    const code = el.querySelector('input[id$="HdnJobCode"]');
    return { text: el.innerText || '', code: code ? code.value : '' };
  });
}
"""
JS_NUMS = r"""
() => [...document.querySelectorAll('a')].map(a => (a.innerText || '').trim())
        .filter(t => /^\d+$/.test(t)).map(Number)
"""


class TechMahindraScraper(Scraper):
    """
    Old ASP.NET site: job cards on a paged list, details open by clicking APPLY.
    Flow per list page: read cards -> open each new job for its Job Summary -> click next page.
    """
    name = "techmahindra"
    key = "job_id"
    server_search = False     # site has no keyword URL: scrape the lists, filter locally

    def __init__(self, cfg=TECHMAHINDRA):
        self.cfg = cfg
        self.headless = cfg["headless"]
        self.mode = None          # how details open: "tab" (new tab) or "same" (same page)

    # ---- reading cards ----
    @staticmethod
    def parse_card(c):
        lines = [l.strip() for l in c["text"].split("\n") if l.strip()]
        lines = [l for l in lines if l.upper() not in ("APPLY/SHORTLIST", "APPLY", "SHORTLIST")]
        if lines and lines[0].upper() in ("IT", "BPS"):
            lines = lines[1:]
        t = " ".join(lines)
        skills = re.search(r"Skill(?:s| Set)\s*:\s*(.*?)\s*Experience", t, re.I)
        exp = re.search(r"Experience\s*:\s*(.*?)\s*Location", t, re.I)
        loc = re.search(r"Location\s*:\s*(.*)$", t, re.I)
        return {
            "title": clean_text(lines[0]) if lines else "",
            "experience": clean_text(exp.group(1)) if exp else "",
            "skills": clean_text(skills.group(1)) if skills else "",
            "location": clean_text(loc.group(1)) if loc else "",
            "code": c["code"].strip(),
        }

    def to_row(self, card, summary=""):
        job_id = card["code"]
        if not job_id:     # no code on the card -> make a stable id from its text
            raw = f"{card['title']}|{card['skills']}|{card['experience']}|{card['location']}"
            job_id = "nocode-" + hashlib.md5(raw.encode("utf-8")).hexdigest()[:10]
        return make_row(self.name, job_id=job_id, title=card["title"], location=card["location"],
                        experience_text=card["experience"], skills=card["skills"],
                        job_link=self.cfg["detail_url"], description=summary)

    # ---- paging ----
    @staticmethod
    def go_next(page, visited):
        nums = sorted(n for n in set(page.evaluate(JS_NUMS)) if n not in visited)
        if nums:
            visited.add(nums[0])
            label = str(nums[0])
            page.get_by_role("link", name=label, exact=True).first.click()
            return label
        for label in (">>", "Next", ">"):
            link = page.get_by_role("link", name=label, exact=True)
            if link.count():
                link.first.click()
                return label
        return None

    @staticmethod
    def replay(page, url, nav_path):
        """Go back to the list page we were on (list pages are not separate URLs)."""
        page.goto(url, wait_until="domcontentloaded")
        settle(page)
        time.sleep(2)
        for label in nav_path:
            page.get_by_role("link", name=label, exact=True).first.click()
            settle(page)
            time.sleep(1.5)

    # ---- job details ----
    @staticmethod
    def apply_button(page, code):
        inp = page.locator(f'input[id$="HdnJobCode"][value="{code}"]')
        card = page.locator("div", has=inp).filter(has_text=re.compile("apply", re.I)).last
        return card.locator("a:has-text('APPLY'), button:has-text('APPLY'), "
                            "input[value*='APPLY' i]").first

    @staticmethod
    def parse_detail(dp):
        body = clean_text(dp.inner_text("body"))
        m = re.search(r"Job Summary\s*(.*)", body)
        summary = m.group(1) if m else ""
        summary = re.split(r"\s(?:Why TechM|Terms of Use|© ?20)", summary)[0]
        return summary[:6000]

    def fetch_detail(self, ctx, page, code, url, nav_path):
        btn = self.apply_button(page, code)
        if btn.count() == 0:
            return ""
        dp = page
        if self.mode in (None, "tab"):
            try:
                with ctx.expect_page(timeout=5000 if self.mode is None else 20000) as pi:
                    btn.click()
                dp = pi.value
                self.mode = "tab"
            except Exception:
                if self.mode == "tab":
                    return ""
                self.mode = "same"
                dp = page
        else:
            btn.click()

        try:
            dp.wait_for_load_state("domcontentloaded")
        except Exception:
            pass
        settle(dp, 10000)
        try:
            dp.wait_for_selector("text=Job Summary", timeout=25000)
        except Exception:
            pass
        time.sleep(1)
        summary = self.parse_detail(dp)

        if dp is page:                       # opened in the same tab -> go back to the list
            try:
                page.go_back(wait_until="domcontentloaded", timeout=30000)
                settle(page)
            except Exception:
                pass
            time.sleep(1)
            on_list = page.locator(f'input[id$="HdnJobCode"][value="{code}"]').count() > 0
            if not on_list or "JobDetails" in page.url:
                self.replay(page, url, nav_path)
        else:
            dp.close()
        return summary

    def fetch_with_retry(self, ctx, page, code, url, nav_path):
        for attempt in range(1, RETRIES + 1):
            summary = ""
            try:
                summary = self.fetch_detail(ctx, page, code, url, nav_path)
            except Exception as e:
                print(f"    attempt {attempt} error: {str(e)[:80]}")
                try:
                    self.replay(page, url, nav_path)
                except Exception:
                    pass
            if summary:
                return summary
            print(f"    attempt {attempt}: summary empty, retrying...")
            on_list = page.locator(f'input[id$="HdnJobCode"][value="{code}"]').count() > 0
            if "JobDetails" in page.url or not on_list:
                try:
                    self.replay(page, url, nav_path)
                except Exception:
                    pass
            time.sleep(2)
        return ""

    # ---- main loop ----
    def scrape_list(self, ctx, page, url, done, emit, seen):
        print(f"\n  == Tech Mahindra list: {url}")
        page.goto(url, wait_until="domcontentloaded")
        settle(page, 15000)
        time.sleep(3)
        for txt in ("Accept", "Accept All", "I Agree"):
            try:
                b = page.get_by_role("button", name=txt)
                if b.count():
                    b.first.click()
                    time.sleep(1)
                    break
            except Exception:
                pass

        visited, nav_path, stale = {1}, [], 0
        for step in range(self.cfg["max_pages"]):
            cards = page.evaluate(JS_CARDS)
            new_cards = []
            for c in cards:
                card = self.parse_card(c)
                k = card["code"] or (card["title"], card["skills"], card["experience"], card["location"])
                if not card["title"] or k in seen:
                    continue
                seen.add(k)
                new_cards.append(card)

            # decide which new cards still need work
            todo = []
            for card in new_cards:
                if card["code"] and card["code"] in done:
                    continue
                if find_keyword(card["title"], card["skills"]) is None:
                    continue                       # skip the slow detail fetch for other roles
                todo.append(card)
            print(f"  step {step + 1}: {len(cards)} cards, {len(new_cards)} new, "
                  f"{len(todo)} to save")

            for card in todo:
                summary = ""
                if self.cfg["fetch_details"] and card["code"]:
                    summary = self.fetch_with_retry(ctx, page, card["code"], url, nav_path)
                row = self.to_row(card, summary)
                print(f"    {row['title']} | summary {len(summary)} chars")
                if self.accept(row):
                    emit(row)

            if not cards:
                break
            stale = stale + 1 if not new_cards else 0
            if stale >= 2:
                break
            label = self.go_next(page, visited)
            if not label:
                break
            nav_path.append(label)
            settle(page)
            time.sleep(2)

    def run(self, done, emit, keyword=None):
        seen = set()
        with browser_page(self.headless, timeout=90000) as (ctx, page):
            for url in self.cfg["start_urls"]:
                self.scrape_list(ctx, page, url, done, emit, seen)


# ============================== 5. DATABASE ==============================
class Database:
    """
    SQLite database (jobs.db). Same rows as the CSV files.
    PRIMARY KEY (source, job_id): saving the same job again updates it, never duplicates it.
    """
    INT_COLS = ("min_experience", "max_experience")

    def __init__(self, path=DB_PATH, table=DB_TABLE):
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
        rows = [r for r in rows if r.get("job_id")]
        self.conn.executemany(self.sql, [self._values(r) for r in rows])
        self.conn.commit()

    def count(self):
        return self.conn.execute(f"SELECT COUNT(*) FROM {self.table}").fetchone()[0]

    def close(self):
        self.conn.close()


# ================================ 6. MAIN ================================
SCRAPERS = {
    "capgemini": CapgeminiScraper,
    "hexaware": HexawareScraper,
    "pwc": PwCScraper,
    "techmahindra": TechMahindraScraper,
}


def run_one(name, keywords, db, limit=None):
    """One site: resume -> search each keyword -> save every row to CSV + SQL -> dedupe."""
    scraper = SCRAPERS[name]()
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

    # sites with their own search run once per keyword; Tech Mahindra runs once (local filter)
    terms = keywords if scraper.server_search else [None]
    try:
        for term in terms:
            print(f"  --- searching: {term or ', '.join(keywords)} ---")
            scraper.run(done, emit, term)
    except LimitReached:
        print(f"  Reached --limit {limit}, stopping this site.")
    except Exception as e:                      # one site failing must not stop the others
        print(f"  [{name} failed] {type(e).__name__}: {e}")
    finally:
        df = store.finalize()
    print(f"  {name}: {count['new']} new rows, {len(df)} total -> {store.path}")


def merge_all(names):
    frames = []
    for name in names:
        path = f"{name}_jobs.csv"
        if os.path.exists(path):
            frames.append(pd.read_csv(path, dtype=str, encoding="utf-8-sig").fillna(""))
    if not frames:
        print("Nothing to merge.")
        return
    merged = pd.concat(frames, ignore_index=True)[COLUMNS]
    merged = merged.drop_duplicates(subset=["source", "job_id"], keep="last")
    try:
        merged.to_csv(MERGED_CSV, index=False, encoding="utf-8-sig")
    except PermissionError:
        raise SystemExit(f"Close {MERGED_CSV} in Excel first, then run again.")
    print(f"\nMerged {len(merged)} jobs -> {MERGED_CSV}")
    print(merged["source"].value_counts().to_string())


# Names you may type for each company (spaces/case/dashes are ignored)
COMPANY_ALIASES = {
    "capgemini": "capgemini", "cap": "capgemini", "gemini": "capgemini",
    "hexaware": "hexaware",
    "pwc": "pwc", "pricewaterhousecoopers": "pwc",
    "techmahindra": "techmahindra", "techm": "techmahindra", "tm": "techmahindra",
}


def resolve_company(text):
    """'Tech Mahindra' / 'techm' / 'PwC' -> internal name, or None if unknown. 'all' -> 'all'."""
    key = re.sub(r"[^a-z]", "", (text or "").lower())
    return "all" if key in ("all", "everything") else COMPANY_ALIASES.get(key)


def ask_company():
    """Keep asking until a valid company name is typed."""
    options = "PwC / Tech Mahindra / Capgemini / Hexaware / all"
    while True:
        name = resolve_company(input(f"Company to scrape ({options}): "))
        if name:
            return name
        print("  Sorry, I do not know that company. Please type one of the options.")


def main():
    ap = argparse.ArgumentParser(description="Scrape jobs from one company career site.")
    ap.add_argument("-c", "--company",
                    help="company name: pwc, techmahindra, capgemini, hexaware or all")
    ap.add_argument("-k", "--keyword",
                    help='job role / keyword, e.g. "data engineer" (comma-separate for several)')
    ap.add_argument("--limit", type=int, default=None,
                    help="stop after N new jobs per company (for testing)")
    args = ap.parse_args()

    # 1. company
    if args.company:
        company = resolve_company(args.company)
        if not company:
            ap.error(f"unknown company '{args.company}'. Choose: pwc, techmahindra, "
                     f"capgemini, hexaware or all")
    else:
        company = ask_company()
    names = list(SCRAPERS) if company == "all" else [company]

    # 2. keyword(s)
    text = args.keyword or input("Job role / keyword (comma separated for several): ")
    KEYWORDS[:] = [k.strip() for k in text.split(",") if k.strip()]
    if not KEYWORDS:
        raise SystemExit("No keyword entered - nothing to search.")
    print(f"\nCompany: {', '.join(names)}  |  Searching for: {', '.join(KEYWORDS)}")

    # 3. run only the chosen scraper(s); every job goes to CSV and SQL
    db = Database()
    try:
        for name in names:
            run_one(name, KEYWORDS, db, args.limit)
        merge_all(list(SCRAPERS))
        print(f"SQL database: {DB_PATH} (table '{DB_TABLE}') now has {db.count()} jobs")
    finally:
        db.close()


if __name__ == "__main__":
    main()