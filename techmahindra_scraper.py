# techmahindra_scraper.py
# pip install playwright pandas
# playwright install chromium

import re, time
import pandas as pd
from playwright.sync_api import sync_playwright

START_URLS = [
    "https://careers.techmahindra.com/",                         # Home Recent Jobs
    "https://careers.techmahindra.com/CurrentOpportunity.aspx",  # IT full list
]
DETAIL_URL = "https://careers.techmahindra.com/JobDetails.aspx"
OUT = "techmahindra_jobs.csv"
FETCH_DETAILS = True
MAX_PAGES = 300
RETRIES = 3
COLUMNS = ["title", "experience", "skills", "location", "apply_link", "summary", "job_ref", "job_id"]
MODE = {"v": None}
OLD = {}   # munnadi save aana CSV data (resume)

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

def clean(s):
    s = str(s).replace("\xa0", " ").replace("Â", " ")
    return re.sub(r"\s+", " ", s).strip()

def settle(pg, t=8000):
    try:
        pg.wait_for_load_state("networkidle", timeout=t)
    except Exception:
        pass

def load_old():
    try:
        df = pd.read_csv(OUT, dtype=str).fillna("")
        return {r["job_id"]: r for r in df.to_dict("records") if r.get("job_id")}
    except Exception:
        return {}

def save(rows):
    ids = {r["job_id"] for r in rows if r["job_id"]}
    extra = [o for j, o in OLD.items() if j not in ids]   # innum reach aagaadha old rows safe-ah irukkum
    pd.DataFrame(rows + extra, columns=COLUMNS).to_csv(OUT, index=False, encoding="utf-8-sig")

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
        "title": clean(lines[0]) if lines else "",
        "experience": clean(exp.group(1)) if exp else "",
        "skills": clean(skills.group(1)) if skills else "",
        "location": clean(loc.group(1)) if loc else "",
        "apply_link": DETAIL_URL,
        "summary": "",
        "job_ref": "",
        "job_id": c["code"].strip(),
    }

def go_next(page, visited):
    nums = sorted(n for n in set(page.evaluate(JS_NUMS)) if n not in visited)
    if nums:
        visited.add(nums[0])
        label = str(nums[0])
        page.get_by_role("link", name=label, exact=True).first.click()
        return label
    for label in (">>", "Next", ">"):
        l = page.get_by_role("link", name=label, exact=True)
        if l.count():
            l.first.click()
            return label
    return None

def replay(page, url, nav_path):
    page.goto(url, wait_until="domcontentloaded")
    settle(page)
    time.sleep(2)
    for label in nav_path:
        page.get_by_role("link", name=label, exact=True).first.click()
        settle(page)
        time.sleep(1.5)

def apply_button(page, code):
    inp = page.locator(f'input[id$="HdnJobCode"][value="{code}"]')
    card = page.locator("div", has=inp).filter(has_text=re.compile("apply", re.I)).last
    return card.locator("a:has-text('APPLY'), button:has-text('APPLY'), input[value*='APPLY' i]").first

def parse_detail(dp):
    body = clean(dp.inner_text("body"))
    ref = re.search(r"Job Reference No\s*:\s*(\w+)", body)
    m = re.search(r"Job Summary\s*(.*)", body)
    summary = m.group(1) if m else ""
    summary = re.split(r"\s(?:Why TechM|Terms of Use|© ?20)", summary)[0]
    return {"summary": summary[:6000], "job_ref": ref.group(1) if ref else ""}

def fetch_detail(ctx, page, code, url, nav_path):
    btn = apply_button(page, code)
    if btn.count() == 0:
        return None

    dp = page
    if MODE["v"] in (None, "tab"):
        try:
            with ctx.expect_page(timeout=5000 if MODE["v"] is None else 20000) as pi:
                btn.click()
            dp = pi.value
            MODE["v"] = "tab"
        except Exception:
            if MODE["v"] == "tab":
                return None
            MODE["v"] = "same"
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
    info = parse_detail(dp)

    if dp is page:
        try:
            page.go_back(wait_until="domcontentloaded", timeout=30000)
            settle(page)
        except Exception:
            pass
        time.sleep(1)
        ok = page.locator(f'input[id$="HdnJobCode"][value="{code}"]').count() > 0
        if not ok or "JobDetails" in page.url:
            replay(page, url, nav_path)
    else:
        dp.close()
    return info

def fetch_with_retry(ctx, page, code, url, nav_path):
    info = None
    for attempt in range(1, RETRIES + 1):
        try:
            info = fetch_detail(ctx, page, code, url, nav_path)
        except Exception as e:
            print(f"    attempt {attempt} error: {str(e)[:80]}")
            info = None
            try:
                replay(page, url, nav_path)
            except Exception:
                pass
        if info and info["summary"]:
            return info
        print(f"    attempt {attempt}: summary kaali, retry...")
        if "JobDetails" in page.url or page.locator(f'input[id$="HdnJobCode"][value="{code}"]').count() == 0:
            try:
                replay(page, url, nav_path)
            except Exception:
                pass
        time.sleep(2)
    return info

def main():
    global OLD
    OLD = load_old()
    print(f"Munnadi save aana jobs: {len(OLD)} (summary irukkura jobs skip aagum)")
    rows, seen = [], set()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        ctx = browser.new_context(viewport={"width": 1400, "height": 900})
        ctx.set_default_timeout(90000)
        page = ctx.new_page()

        for url in START_URLS:
            print("\n== Scraping:", url)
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
            for i in range(MAX_PAGES):
                cards = page.evaluate(JS_CARDS)
                new_rows, todo = [], []
                for c in cards:
                    row = parse_card(c)
                    key = row["job_id"] or (row["title"], row["skills"], row["experience"], row["location"])
                    if not row["title"] or key in seen:
                        continue
                    seen.add(key)
                    old = OLD.get(row["job_id"])
                    if old and old.get("summary"):
                        row["summary"] = old["summary"]
                        row["job_ref"] = old.get("job_ref", "")
                    else:
                        todo.append(row)
                    rows.append(row)
                    new_rows.append(row)
                print(f"page step {i+1}: {len(cards)} cards, {len(new_rows)} new, {len(todo)} summary-ku venum, total {len(rows)}")
                save(rows)

                if FETCH_DETAILS:
                    for r in todo:
                        if not r["job_id"]:
                            continue
                        info = fetch_with_retry(ctx, page, r["job_id"], url, nav_path)
                        if info:
                            r.update(info)
                        print(f"  {r['title']} | ref {r['job_ref']} | summary {len(r['summary'])} chars")
                        save(rows)

                if not cards:
                    break
                stale = stale + 1 if not new_rows else 0
                if stale >= 2:
                    break
                label = go_next(page, visited)
                if not label:
                    break
                nav_path.append(label)
                settle(page)
                time.sleep(2)

        browser.close()

    save(rows)
    blank = sum(1 for r in rows if not r["summary"])
    print(f"\nDONE: {len(rows)} jobs saved -> {OUT} | summary innum kaali: {blank}")

if __name__ == "__main__":
    main()