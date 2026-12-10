"""
config.py  -  ALL settings for job_scraper.py
=============================================
Edit this file, save it, then run:

    python job_scraper.py

No questions are asked in the terminal. Everything is read from this file.

The four settings you will change most often are at the top:
    1. COUNTRY      - which country's jobs to keep
    2. SELECTED_COMPANIES - list of companies to scrape
    3. KEYWORDS     - which job roles to search for
    4. DAYS_BACK    - how many days of job postings to collect

Everything below section 4 is optional fine-tuning.
"""

# =====================================================================
# 1. COUNTRY
# =====================================================================
COUNTRY = "India"                # default country

# Short codes some sites use for the same country (e.g. "IN" instead of "India").
# If you change COUNTRY, change these too (e.g. United States -> ["US", "USA"]).
COUNTRY_CODES = ["IN", "IND"]

COUNTRY_ONLY = True              # True = drop jobs whose country is not COUNTRY

# NOTE: some sites use a country-specific search link (Capgemini "country",
# Hexaware "search_url", Birlasoft "list_url" in section 9). Those are set
# for India. If you change COUNTRY, update those links as well
# (open the site, choose the country, copy the address-bar URL).
# PwC's link follows COUNTRY automatically.


# =====================================================================
# 2. COMPANIES
# =====================================================================
# Only the companies in this list are scraped; all others are skipped.
# To add or remove a company, just edit this list.
#
# Available: "capgemini", "hexaware", "pwc", "birlasoft", "eclerx"
# Names are not case-sensitive ("PwC" and "pwc" both work).
# Use ["all"] to scrape every company.
SELECTED_COMPANIES = ["hexaware"]


# =====================================================================
# 3. JOB ROLES / KEYWORDS
# =====================================================================
# Add, remove or change roles here. Each one is searched separately.
# Matching is by whole words and ignores endings:
# "data engineer" also finds "Data Engineering" and "Data Engineers".
KEYWORDS = [
    "data engineer",
    "python developer",
]

MATCH_DESCRIPTION = True         # True = also look for the keyword inside the job description


# =====================================================================
# 4. DATE RANGE
# =====================================================================
# How many days of postings to collect:
#   7  = last 7 days
#   15 = last 15 days
#   30 = last 30 days
#   None (or 0) = all available jobs, no date limit
DAYS_BACK = 7

KEEP_IF_NO_DATE = True           # keep jobs whose posted date is unknown


# =====================================================================
# 5. EXTRA FILTERS  (optional)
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
# 6. LIMITS & BEHAVIOUR
# =====================================================================
# Stop after this many NEW jobs per company (handy for quick tests, e.g. 5).
# None = no limit.
MAX_JOBS_PER_COMPANY = None

# If nothing matches, the program suggests a corrected keyword (typo fix).
# True  = automatically search again with the corrected keyword
# False = only print the suggestion
AUTO_RETRY_WITH_SUGGESTION = True


# =====================================================================
# 7. BROWSER, RETRIES & DELAYS
# =====================================================================
HEADLESS = True                  # False = watch the browser (useful for debugging)
MIN_DELAY, MAX_DELAY = 1.5, 3.5  # random pause between browser page loads (seconds)
RETRIES = 3                      # how many times to retry a failed page
PAGE_LOAD_TIMEOUT_MS = 45000     # browser page-load timeout (milliseconds)
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


# =====================================================================
# 8. OUTPUT FILES
# =====================================================================
# Folder for all output files. "" = the current folder (same as before).
# Example: "output"  -> files go into an "output" folder (created automatically).
OUTPUT_DIR = ""

MERGED_CSV = "all_jobs.csv"      # all companies merged together
SAVE_TO_SQL = True               # False = CSV files only, no SQLite database
DB_PATH = "jobs.db"              # SQLite database file
DB_TABLE = "jobs"

# Column order of every CSV and the SQL table. Do not change unless you also change the code.
COLUMNS = ["source", "keyword", "job_id", "title", "location", "min_experience", "max_experience",
           "skills", "posted_date", "job_link", "description"]


# =====================================================================
# 9. PER-SITE SETTINGS  (advanced - usually no need to touch)
# =====================================================================
CAPGEMINI = {
    "api_url": "https://www.capgemini.com/wp-json/macs/v1/jobs",
    "country": "in-en",          # India site code; change if COUNTRY changes
    "page_size": 11,
    "max_pages": None,           # None = all pages
    "search_param": "search",    # API parameter for the keyword (None = fetch all, filter locally)
}

PWC = {
    # Follows COUNTRY automatically. If the site ignores "qcountry", set the
    # country on the site, copy the address-bar URL and paste it here.
    "search_url": ("https://jobs-ta.pwc.com/global/en/search-results?qcountry="
                   + COUNTRY.replace(" ", "+")),
    "page_size": 10,
    "max_pages": 5,
}

HEXAWARE = {
    # India-specific link (locationId). Replace it if COUNTRY changes.
    "search_url": ("https://fa-etqo-saasfaprod1.fa.ocs.oraclecloud.com/hcmUI/CandidateExperience"
                   "/en/sites/CX_1/jobs?location=India&locationId=300000000446279"
                   "&locationLevel=country&mode=location"),
    "page_size": 10,
    "max_pages": 5,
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
}

BIRLASOFT = {
    "base_url": "https://jobs.birlasoft.com",
    "list_url": "https://jobs.birlasoft.com/go/India/684744/",   # India-only job list
    "page_size": 25,             # the site shows 25 jobs per list page
    "max_pages": 40,             # safety cap
    "delay": 1,                  # seconds between requests
}