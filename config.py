"""
config.py  -  ALL settings for job_scraper.py
=============================================
Edit this file, save it, then run ONE company at a time from the terminal:

    python job_scraper.py Capgemini
    python job_scraper.py Hexaware
    python job_scraper.py PwC
    python job_scraper.py Birlasoft
    python job_scraper.py eClerx
    python job_scraper.py all          <- runs all five companies

The company is typed in the terminal (not in this file).
No questions are asked in the terminal. Everything else is read from this file.

The three settings you will change most often are at the top:
    1. COUNTRY      - which country's jobs to keep
    2. KEYWORDS     - which job roles to search for
    3. DAYS_BACK    - how many days of job postings to collect

Everything after that is optional fine-tuning.
"""

import re
from urllib.parse import parse_qs, urlparse

# =====================================================================
# 1. COUNTRY
# =====================================================================
COUNTRY = "India"                # default country

# Short codes some sites use for the same country (e.g. "IN" instead of "India").
# If you change COUNTRY, change these too (e.g. United States -> ["US", "USA"]).
COUNTRY_CODES = ["IN", "IND"]

COUNTRY_ONLY = True              # True = drop jobs whose country is not COUNTRY

# Country-specific site settings. Unknown countries remain unconfigured and are
# stopped with a clear config error.
COUNTRY_SITE_SETTINGS = {
    "India": {
        "capgemini_country_code": "en-in",     # API country-language code returned for India
        "hexaware_search_url": (
            "https://fa-etqo-saasfaprod1.fa.ocs.oraclecloud.com/hcmUI/CandidateExperience"
            "/en/sites/CX_1/jobs?location=India&locationId=300000000446279"
            "&locationLevel=country&mode=location"
        ),
        "birlasoft_list_url": "https://jobs.birlasoft.com/go/India/684744/",
    },
}

CURRENT_COUNTRY_SITE_SETTINGS = COUNTRY_SITE_SETTINGS.get(COUNTRY)
if CURRENT_COUNTRY_SITE_SETTINGS is None:
    CURRENT_COUNTRY_SITE_SETTINGS = {
        "capgemini_country_code": None,
        "hexaware_search_url": None,
        "birlasoft_list_url": None,
    }

CAPGEMINI_COUNTRY_CODE = CURRENT_COUNTRY_SITE_SETTINGS["capgemini_country_code"]
HEXAWARE_SEARCH_URL = CURRENT_COUNTRY_SITE_SETTINGS["hexaware_search_url"]
BIRLASOFT_LIST_URL = CURRENT_COUNTRY_SITE_SETTINGS["birlasoft_list_url"]

# PwC's link follows COUNTRY automatically.


# =====================================================================
# 2. JOB ROLES / KEYWORDS
# =====================================================================
# (Companies are NOT chosen here. Type the company in the terminal:
#  python job_scraper.py Capgemini   or   python job_scraper.py all)
#
# Add, remove or change roles here. Each one is searched separately.
# Matching is by whole words and ignores endings:
# "data engineer" also finds "Data Engineering" and "Data Engineers".
KEYWORDS = [
    "data engineer",
    "data analyst",
    "business analyst",
    "software engineer",
]

MATCH_DESCRIPTION = True         # True = also look for the keyword inside the job description


# =====================================================================
# 3. DATE RANGE
# =====================================================================
# How many days of postings to collect:
#   7  = last 7 days
#   15 = last 15 days
#   30 = last 30 days
#   0 = all available jobs, no date limit
#   None = all available jobs, no date limit
DAYS_BACK = 30

KEEP_IF_NO_DATE = True           # keep jobs whose posted date is unknown (the date stays EMPTY)

# Every date is saved as YYYY-MM-DD. For a date like 03/04/2026 that could be read
# two ways: True = day first (3 April), False = month first (March 4).
# (Dates such as 25/04/2026 are never ambiguous and are always read correctly.)
DATE_DAY_FIRST = True

# True = a saved job with an empty posted_date is opened again on the next run, so
# dates that were missed in the past get filled in. Set to False once your CSV is
# complete if you do not want to re-open jobs whose date the website never gives.
RESCRAPE_MISSING_DATES = True


# =====================================================================
# 4. EXTRA FILTERS  (optional)
# =====================================================================
# Drop jobs whose TITLE contains any of these words. Empty list = drop nothing.
# Example: ["intern", "trainee", "director"]
EXCLUDE_KEYWORDS = []

# Only keep jobs in these cities (applies to ALL companies).
# None = keep every city.
# Format: city name -> list of words that count as that city.
# Example:
# CITIES = {
#     "Chennai":   ["chennai"],
#     "Bangalore": ["bangalore", "bengaluru"],
#     "Mumbai":    ["mumbai", "airoli"],
# }
CITIES = None

# Your own experience in years. Jobs that ask for MORE than this minimum are dropped.
# None = no experience filter.
MY_EXPERIENCE_YEARS = None
KEEP_IF_NO_EXPERIENCE = True     # keep jobs that do not mention experience


# =====================================================================
# 5. LIMITS & BEHAVIOUR
# =====================================================================
# Stop after this many NEW jobs per company (handy for quick tests, e.g. 5).
# None = no limit.
MAX_JOBS_PER_COMPANY = None

# If nothing matches, the program suggests a corrected keyword (typo fix).
# True  = automatically search again with the corrected keyword
# False = only print the suggestion
AUTO_RETRY_WITH_SUGGESTION = True


# =====================================================================
# 6. BROWSER, RETRIES, DELAYS & SPEED
# =====================================================================
HEADLESS = True                  # False = watch the browser (useful for debugging)
MIN_DELAY, MAX_DELAY = 1.5, 3.5  # random pause between browser page loads (seconds)
RETRIES = 3                      # how many times to retry a failed request / page
PAGE_LOAD_TIMEOUT_MS = 45000     # browser page-load timeout (milliseconds)
HTTP_TIMEOUT = (10, 60)          # (connect, read) timeout in seconds for API / HTML requests
WORKERS = 4                      # job pages opened at the same time for API-based sites
                                 # (Capgemini, Hexaware, eClerx, Birlasoft). 1 = one by one.
                                 # If a site starts returning errors, lower this to 2 or 1.
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# True = save the FIRST raw API answer / page of every company into DEBUG_DIR, so you
# can open it and see the real field names (very useful when a field comes out empty).
DEBUG_SAVE_RAW = False
DEBUG_DIR = "debug"


# =====================================================================
# 7. OUTPUT FILES
# =====================================================================
# Folder for all output files. "" = the current folder (same as before).
# Example: "output"  -> files go into an "output" folder (created automatically).
OUTPUT_DIR = ""

# The ONE CSV file. Every company's jobs are saved here (no per-company CSV files).
MERGED_CSV = "all_jobs.csv"
SAVE_TO_SQL = True               # False = CSV file only, no SQLite database
DB_PATH = "jobs.db"              # SQLite database file
DB_TABLE = "jobs"

# Column order of the CSV and the SQL table. Do not change unless you also change the code.
# (An older all_jobs.csv / jobs.db without the "country" column is upgraded automatically.)
COLUMNS = ["source", "keyword", "job_id", "title", "location", "country", "min_experience",
           "max_experience", "skills", "posted_date", "job_link", "description"]


# =====================================================================
# 8. PER-SITE SETTINGS  (advanced - usually no need to touch)
# =====================================================================
# "server_keyword_search": True  = ask the website to search for each keyword (fast).
#                          False = list ALL jobs once and match the keywords here (slower,
#                                  but finds jobs the website's own search would miss).
# "max_pages": None = keep going until the site has no more pages (recommended).

CAPGEMINI = {
    # JSON API that supplies the careers job-search list
    "api_url": "https://cg-jobstream-api.azurewebsites.net/api/job-search",
    "country_code": CAPGEMINI_COUNTRY_CODE,
    "search_param": "query",
    # tried if the code above returns no jobs
    "fallback_codes": ["in-en"] if COUNTRY == "India" else [],
    "page_size": 50,
    "max_pages": None,           # None = all pages
    "detail_delay": 0.3,         # seconds between requests
    "server_keyword_search": True,
    # The API record is checked for these fields first; if none holds a date, the
    # official job page (careers.capgemini.com) is opened and its "datePosted" is used.
    "api_date_fields": ["datePosted", "date_posted", "posted_date", "postedDate",
                        "posted_at", "posting_date", "publish_date", "created_date"],
    # Last resort only, if neither of the above gives a date. These are NOT the original
    # posting date (indexed_at = when the search index saw the job, update_date = last
    # edit), so they are OFF by default. Example: ["indexed_at"]
    "fallback_date_fields": [],
    # Only job pages on these sites are opened to read the posted date.
    "page_hosts": ["capgemini.com"],
}

PWC = {
    # Follows COUNTRY automatically. If the site ignores "qcountry", set the
    # country on the site, copy the address-bar URL and paste it here.
    "search_url": ("https://jobs-ta.pwc.com/global/en/search-results?qcountry="
                   + COUNTRY.replace(" ", "+")),
    "page_size": 10,
    "max_pages": None,           # None = until the site has no more results (was 5 = only 50 jobs!)
    "detail_delay": 0.5,         # extra pause (seconds) after each job page
    "block_resources": True,     # skip images/fonts/video in the browser (much faster)
    "server_keyword_search": True,
}


def _hexaware_parts(url):
    """Split the Hexaware search link into the Oracle host, site name and country id."""
    if not url:
        return None, None, None
    u = urlparse(url)
    m = re.search(r"/sites/([^/]+)", u.path)
    loc = (parse_qs(u.query).get("locationId") or [None])[0]
    return f"{u.scheme}://{u.netloc}", (m.group(1) if m else "CX_1"), loc


_HX_HOST, _HX_SITE, _HX_LOCATION_ID = _hexaware_parts(HEXAWARE_SEARCH_URL)

HEXAWARE = {
    "search_url": HEXAWARE_SEARCH_URL,
    # Hexaware now uses the Oracle REST API (no browser needed). These three are
    # worked out from search_url above - normally nothing to change.
    "host": _HX_HOST,
    "site": _HX_SITE,
    "location_id": _HX_LOCATION_ID,   # the country filter. None = filter by country here instead
    "page_size": 25,
    "max_pages": None,           # None = all listing pages
    "delay": 0.3,                # seconds between job-detail requests
    "cities": None,              # None = every city (use CITIES in section 4 for a global filter)
    "corporate_description": True,   # add the "About Hexaware" text to the description
    "server_keyword_search": True,
}

ECLERX = {
    "host": "https://fa-ewji-saasfaprod1.fa.ocs.oraclecloud.com",
    "site": "CX_1",
    "page_size": 25,
    "max_pages": None,           # None = all listing pages
    "delay": 0.3,                # seconds between job-detail requests
    # eClerx-only city filter, checked BEFORE opening each job (saves time).
    # Set to None to keep every location in COUNTRY.
    "cities": {
        "Coimbatore": ["coimbatore", "kovai"],
        "Chennai": ["chennai"],
        "Bangalore": ["bangalore", "bengaluru"],
        "Mumbai": ["mumbai", "airoli"],      # also matches "Navi Mumbai"
        "Pune": ["pune"],
    },
    "corporate_description": False,
    "server_keyword_search": True,
}

BIRLASOFT = {
    "base_url": "https://jobs.birlasoft.com",
    "list_url": BIRLASOFT_LIST_URL,
    "page_size": 25,             # the site shows 25 jobs per list page
    "max_pages": None,           # None = until the list ends (the site's own count is used)
    "delay": 0.5,                # seconds between requests
    # True = stop reading list pages once a whole page is older than DAYS_BACK
    # (only if the list is really sorted newest-first; checked while running).
    "stop_when_older": True,
    "server_keyword_search": True,
}