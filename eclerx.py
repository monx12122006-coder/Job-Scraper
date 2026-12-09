"""
eClerx Data Engineering job scraper (Oracle Cloud HCM "Candidate Experience" site)

Filters : Coimbatore, Chennai, Bangalore, Mumbai, Pune | Data Engineering related roles
          | posted in last 30 days
Output  : eclerx_jobs.csv
Columns : Job ID, Job Title, Location, Posted Date, Skills, Experience, Qualifications,
          Responsibilities, Job Description, Job Link
Debug   : eclerx_debug_list.json / eclerx_debug_detail.json (first API responses)

Install : pip install requests beautifulsoup4
Run     : python eclerx_job_scraper.py
"""
import csv
import json
import re
import time
from datetime import datetime, timedelta

import requests
from bs4 import BeautifulSoup

# ---------------- settings ----------------
HOST = "https://fa-ewji-saasfaprod1.fa.ocs.oraclecloud.com"
SITE = "CX_1"
API = f"{HOST}/hcmRestApi/resources/latest"
LIST_URL = f"{API}/recruitingCEJobRequisitions"
DETAIL_URL = f"{API}/recruitingCEJobRequisitionDetails"
JOB_LINK = HOST + "/hcmUI/CandidateExperience/en/sites/" + SITE + "/job/{id}"

OUT = "eclerx_jobs.csv"
DAYS = 30
PAGE_SIZE = 25
HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}

# City -> words that count as that city in a job's location text
CITIES = {
    "Coimbatore": ["coimbatore", "kovai"],
    "Chennai": ["chennai"],
    "Bangalore": ["bangalore", "bengaluru"],
    "Mumbai": ["mumbai", "airoli"],      # also matches "Navi Mumbai"
    "Pune": ["pune"],
}

# Data-engineering role detection
TITLE_KEYWORDS = [
    "data engineer", "data engineering", "etl", "big data", "data pipeline",
    "data architect", "data platform", "databricks", "pyspark", "snowflake",
    "data warehouse", "data lake", "analytics engineer", "dataops",
]
# A job whose title does not match is still kept if its text mentions these
# at least DESC_MIN_MENTIONS times in total.
DESC_TERMS = ["data engineer", "data engineering", "etl", "data pipeline",
              "data warehouse", "pyspark", "databricks"]
DESC_MIN_MENTIONS = 2


# ---------------- helpers ----------------
def match_cities(location_text):
    low = (location_text or "").lower()
    return [city for city, words in CITIES.items() if any(w in low for w in words)]


def html_to_text(raw):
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


def first(d, *keys):
    for k in keys:
        v = d.get(k)
        if v not in (None, "", [], {}):
            return v
    return ""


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


def find_skills(text):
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


def is_data_engineering(title, full_text):
    t = (title or "").lower()
    if any(k in t for k in TITLE_KEYWORDS):
        return True, "title"
    f = (full_text or "").lower()
    n = sum(f.count(term) for term in DESC_TERMS)
    if n >= DESC_MIN_MENTIONS:
        return True, f"description ({n} mentions)"
    return False, ""


# ---------------- API ----------------
def get_json(url, params, retries=4):
    last = None
    for attempt in range(retries):
        try:
            r = requests.get(url, params=params, headers=HEADERS, timeout=60)
            if r.status_code == 200:
                return r.json()
            last = f"HTTP {r.status_code}: {r.text[:300]}"
        except (requests.RequestException, ValueError) as e:
            last = str(e)
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(last)


def list_page(offset):
    finder = (f"findReqs;siteNumber={SITE},limit={PAGE_SIZE},offset={offset},"
              f"sortBy=POSTING_DATES_DESC")
    params = {"onlyData": "true", "finder": finder,
              "expand": "requisitionList.secondaryLocations"}
    try:
        return get_json(LIST_URL, params)
    except RuntimeError:
        params.pop("expand")  # some tenants reject the expand
        return get_json(LIST_URL, params)


def fetch_all_listings():
    """Walk every page. The next offset is the number of jobs actually received,
    so a short page can never cause jobs to be skipped. Any failed page stops the
    run with an error instead of silently losing jobs."""
    jobs, seen, offset, total = [], set(), 0, None
    while True:
        data = list_page(offset)
        if offset == 0:
            with open("eclerx_debug_list.json", "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
        item = (data.get("items") or [{}])[0]
        batch = item.get("requisitionList") or []
        if total is None:
            total = item.get("TotalJobsCount", len(batch))
        for j in batch:
            jid = str(first(j, "Id", "RequisitionId"))
            if jid not in seen:
                seen.add(jid)
                jobs.append(j)
        print(f"  fetched {len(jobs)} / {total}")
        if not batch:
            break
        offset += len(batch)
        if offset >= (total or 0):
            break
        time.sleep(0.5)
    if total and len(jobs) < total:
        print(f"WARNING: only {len(jobs)} of {total} openings were received. Run again.")
    else:
        print(f"All pages collected: {len(jobs)} of {total} openings.")
    return jobs


def fetch_detail(job_id, save_debug=False):
    params = {"onlyData": "true", "expand": "all",
              "finder": f'ById;Id="{job_id}",siteNumber={SITE}'}
    data = get_json(DETAIL_URL, params)
    if save_debug:
        with open("eclerx_debug_detail.json", "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    items = data.get("items") or []
    return items[0] if items else {}


# ---------------- main ----------------
def listing_locations(j):
    parts = [str(first(j, "PrimaryLocation", "Location"))]
    for s in j.get("secondaryLocations") or []:
        parts.append(str(first(s, "Name", "LocationName", "PrimaryLocation")))
    return " | ".join(p for p in parts if p)


def main():
    cutoff = datetime.now() - timedelta(days=DAYS)
    print("Reading job list from eClerx ...")
    listings = fetch_all_listings()
    print(f"Total openings on site: {len(listings)}\n")

    other_india, candidates, per_city = {}, [], {}
    for j in listings:
        loc = listing_locations(j)
        cities = match_cities(loc)
        posted = parse_date(first(j, "PostedDate", "PostingStartDate"))
        if not cities:
            if "india" in loc.lower():
                other_india[loc] = other_india.get(loc, 0) + 1
            continue
        if posted and posted < cutoff:
            continue
        for c in cities:
            per_city[c] = per_city.get(c, 0) + 1
        candidates.append((j, loc, posted))

    print(f"Openings in {', '.join(CITIES)} posted in the last {DAYS} days "
          f"(before role check): {len(candidates)}")
    for c, n in sorted(per_city.items()):
        print(f"   {c}: {n}")
    if other_india:
        print("\nOther India locations (excluded):")
        for k, v in sorted(other_india.items(), key=lambda x: -x[1])[:10]:
            print(f"   {v:3}  {k}")
    print()

    rows = []
    for n, (j, loc, posted) in enumerate(candidates, 1):
        job_id = str(first(j, "Id", "RequisitionId"))
        title = str(first(j, "Title", "Name"))
        try:
            d = fetch_detail(job_id, save_debug=(n == 1))
        except RuntimeError as e:
            print(f"  [{n}/{len(candidates)}] detail error for {job_id} {title}: {e}")
            d = {}

        desc = html_to_text(first(d, "ExternalDescriptionStr", "Description", "ShortDescriptionStr")
                            or first(j, "ShortDescriptionStr"))
        qual = html_to_text(first(d, "ExternalQualificationsStr", "Qualifications"))
        resp = html_to_text(first(d, "ExternalResponsibilitiesStr", "Responsibilities"))
        skills = html_to_text(first(d, "Skills", "RequiredSkills"))
        for section in (desc, qual, resp):  # search each section on its own
            if skills:
                break
            skills = find_skills(section)
        exp = find_experience(qual, desc, resp, title)

        ok, why = is_data_engineering(title, "\n".join([title, desc, qual, resp]))
        status = f"SAVED ({why})" if ok else "skipped"
        print(f"  [{n}/{len(candidates)}] {title[:42]:43} {loc[:24]:25} {str(posted)[:10]:11} {status}")
        if not ok:
            continue

        if not posted:
            posted = parse_date(first(d, "ExternalPostedStartDate", "PostedDate"))
        rows.append({
            "Job ID": job_id,
            "Job Title": title,
            "Location": loc,
            "Posted Date": posted.strftime("%Y-%m-%d") if posted else "",
            "Skills": skills,
            "Experience": exp,
            "Qualifications": qual,
            "Responsibilities": resp,
            "Job Description": desc,
            "Job Link": JOB_LINK.format(id=job_id),
        })
        time.sleep(0.3)

    rows.sort(key=lambda r: r["Posted Date"], reverse=True)
    cols = ["Job ID", "Job Title", "Location", "Posted Date", "Skills", "Experience",
            "Qualifications", "Responsibilities", "Job Description", "Job Link"]
    with open(OUT, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    print(f"\nSaved {len(rows)} jobs -> {OUT}")


if __name__ == "__main__":
    main()