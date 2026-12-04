# merge_jobs.py  (v5 — saves to CSV AND SQLite)
import os
import re
import sqlite3
from datetime import datetime
import pandas as pd

FILES = {
    "Capgemini":     "capgemini_jobs.csv",
    "TechMahindra":  "techmahindra_jobs.csv",
    "PwC":           "pwc_jobs.csv",
    "Hexaware":      "hexaware_jobs.csv",
}
CSV_OUTPUT = "merged_jobs.csv"
DB_OUTPUT  = "jobs.db"
TABLE_NAME = "jobs"

COLS = ["company", "job_id", "title", "location",
        "experience", "skills", "description", "posted_date", "job_link"]


# ---------------------------------------------------------------
# HELPERS
# ---------------------------------------------------------------
def clean_text(x):
    if x is None or (isinstance(x, float) and pd.isna(x)):
        return ""
    s = str(x)
    s = re.sub(r"<[^>]+>", " ", s)
    s = s.replace("\xa0", " ").replace("Â", " ")
    return " ".join(s.split()).strip()


def norm_date(x):
    s = clean_text(x)
    if not s:
        return ""
    s = s.split("T")[0].split(" ")[0]
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%m/%d/%Y",
                "%Y/%m/%d", "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return s


def load_csv(path):
    if not os.path.exists(path):
        print(f"⚠️  Missing file: {path} — skipping")
        return None
    return pd.read_csv(path, dtype=str, encoding="utf-8-sig").fillna("")


def _col(df, *names):
    for n in names:
        if n in df.columns:
            return df[n].astype(str).fillna("")
    return pd.Series([""] * len(df))


# ---------------------------------------------------------------
# EXPERIENCE EXTRACTOR
# ---------------------------------------------------------------
_EXP_PATTERNS = [
    re.compile(r"(\d{1,2}\s*(?:-|–|to)\s*\d{1,2}\s*\+?\s*(?:years?|yrs?))", re.I),
    re.compile(r"(\d{1,2}\s*\+\s*(?:years?|yrs?))", re.I),
    re.compile(r"((?:minimum|min\.?|at least|over|above)\s*\d{1,2}\s*(?:years?|yrs?))", re.I),
    re.compile(r"(\d{1,2}\s*(?:years?|yrs?))", re.I),
    re.compile(r"\b(fresher[s]?|entry[\s-]?level)\b", re.I),
]


def extract_experience(*texts):
    for t in texts:
        t = clean_text(t)
        if not t:
            continue
        for pat in _EXP_PATTERNS:
            m = pat.search(t)
            if m:
                return clean_text(m.group(1))
    return ""


# ---------------------------------------------------------------
# NORMALIZERS
# ---------------------------------------------------------------
def normalize_capgemini(df):
    posted = _col(df, "posted_date")
    posted = posted.where(posted.str.strip() != "", _col(df, "update_date"))
    posted = posted.where(posted.str.strip() != "", _col(df, "indexed_at"))
    return pd.DataFrame({
        "job_id":      _col(df, "id"),
        "title":       _col(df, "title"),
        "location":    _col(df, "location"),
        "experience":  "",
        "skills":      "",
        "description": _col(df, "description_stripped", "description"),
        "posted_date": posted,
        "job_link":    _col(df, "apply_job_link"),
    })


def normalize_techmahindra(df):
    return pd.DataFrame({
        "job_id":      _col(df, "job_id"),
        "title":       _col(df, "title"),
        "location":    _col(df, "location"),
        "experience":  _col(df, "experience"),
        "skills":      _col(df, "skills"),
        "description": _col(df, "summary"),
        "posted_date": "",
        "job_link":    _col(df, "apply_link"),
    })


def normalize_pwc_or_hexaware(df):
    exp_min = _col(df, "Min Experience")
    exp_max = _col(df, "Max Experience")
    txt = pd.Series([""] * len(df))
    both    = (exp_min != "") & (exp_max != "")
    onlymin = (exp_min != "") & (exp_max == "")
    onlymax = (exp_min == "") & (exp_max != "")
    txt[both]    = exp_min[both] + "-" + exp_max[both] + " years"
    txt[onlymin] = exp_min[onlymin] + "+ years"
    txt[onlymax] = exp_max[onlymax] + " years"
    return pd.DataFrame({
        "job_id":      _col(df, "Job ID"),
        "title":       _col(df, "Job Title"),
        "location":    _col(df, "Location"),
        "experience":  txt,
        "skills":      "",
        "description": _col(df, "Job Description"),
        "posted_date": _col(df, "Posted Date"),
        "job_link":    _col(df, "Job Link"),
    })


# ---------------------------------------------------------------
# SQL SAVE
# ---------------------------------------------------------------
def save_to_sql(df, db_path=DB_OUTPUT, table=TABLE_NAME):
    """
    Save the merged DataFrame into a SQLite database.
    - Creates the DB if it doesn't exist.
    - Replaces the table if it already exists (idempotent).
    - Creates an index on company + posted_date for fast queries.
    - Adds a small summary view.
    """
    conn = sqlite3.connect(db_path)
    try:
        df.to_sql(table, conn, if_exists="replace", index=False)

        cur = conn.cursor()

        # Indexes for common filters
        cur.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_company "
                    f"ON {table}(company)")
        cur.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_posted "
                    f"ON {table}(posted_date)")
        cur.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_title "
                    f"ON {table}(title)")

        # Summary view: rows per company with date range
        cur.execute(f"DROP VIEW IF EXISTS experience_summary")
        cur.execute(f"""
            CREATE VIEW experience_summary AS
            SELECT
                company,
                COUNT(*)                              AS total_jobs,
                SUM(CASE WHEN experience <> '' THEN 1 ELSE 0 END) AS with_experience,
                SUM(CASE WHEN experience  = '' THEN 1 ELSE 0 END) AS missing_experience,
                MIN(posted_date)                      AS oldest_posted,
                MAX(posted_date)                      AS newest_posted
            FROM {table}
            GROUP BY company
            ORDER BY total_jobs DESC
        """)

        conn.commit()

        # Quick sanity check
        n_rows = cur.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        n_companies = cur.execute(f"SELECT COUNT(DISTINCT company) FROM {table}").fetchone()[0]
        print(f"\n💾 SQL saved → {db_path}")
        print(f"   table '{table}': {n_rows} rows, {n_companies} companies")
        print(f"   indexes: company, posted_date, title")
        print(f"   view   : experience_summary")
    finally:
        conn.close()


# ---------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------
def main():
    normalizers = {
        "Capgemini":    normalize_capgemini,
        "TechMahindra": normalize_techmahindra,
        "PwC":          normalize_pwc_or_hexaware,
        "Hexaware":     normalize_pwc_or_hexaware,
    }

    parts = []
    for company, path in FILES.items():
        df = load_csv(path)
        if df is None or df.empty:
            print(f"⚠️  {company}: empty or missing — skipping")
            continue
        print(f"✔️  {company}: {len(df)} rows loaded")
        norm = normalizers[company](df).copy()
        norm["company"] = company
        for c in ["title", "location", "experience", "skills", "description",
                  "job_id", "job_link"]:
            norm[c] = norm[c].apply(clean_text)
        norm["posted_date"] = norm["posted_date"].apply(norm_date)
        parts.append(norm)

    if not parts:
        print("❌ No data to merge.")
        return

    merged = pd.concat(parts, ignore_index=True)
    merged = merged[(merged["title"].str.len() > 0) |
                    (merged["description"].str.len() > 0)]

    # Fill missing experience from skills / title / description
    filled = 0
    for i, r in merged.iterrows():
        if r["experience"]:
            continue
        found = extract_experience(r["skills"], r["title"], r["description"])
        if found:
            merged.at[i, "experience"] = found
            filled += 1
    print(f"🔎 Filled {filled} missing experience values from text")

    merged = merged[COLS]

    # Dedup
    before = len(merged)
    merged = merged.drop_duplicates(
        subset=["company", "job_id", "title", "job_link"], keep="first")
    print(f"🧹 Dropped {before - len(merged)} duplicate rows")

    merged = merged.sort_values(["company", "posted_date"],
                                ascending=[True, False]).reset_index(drop=True)

    # ---- Save CSV ----
    merged.to_csv(CSV_OUTPUT, index=False, encoding="utf-8-sig")
    print(f"\n✅ CSV saved → {CSV_OUTPUT}  ({len(merged)} jobs)")

    # ---- Save SQL ----
    save_to_sql(merged)

    # ---- Coverage report ----
    print("\nPer-company coverage:")
    print("-" * 55)
    print(f"{'Company':<15}{'Total':>8}{'With Exp':>10}{'Missing':>10}")
    print("-" * 55)
    for company in merged["company"].unique():
        sub = merged[merged["company"] == company]
        has = (sub["experience"] != "").sum()
        print(f"{company:<15}{len(sub):>8}{has:>10}{len(sub) - has:>10}")
    print("-" * 55)


if __name__ == "__main__":
    main()