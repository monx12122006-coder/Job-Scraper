"""Indigo Night analytics dashboard for the local job scraper project."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import streamlit as st

try:
    import plotly.express as px
    import plotly.graph_objects as go
    PLOTLY_AVAILABLE = True
except ImportError:
    px = None
    go = None
    PLOTLY_AVAILABLE = False


st.set_page_config(
    page_title="Job Scraper Analytics",
    page_icon="◈",
    layout="wide",
    initial_sidebar_state="expanded",
)

BASE_DIR = Path(__file__).resolve().parent
REQUIRED_COLUMNS = [
    "source",
    "keyword",
    "job_id",
    "title",
    "location",
    "country",
    "min_experience",
    "max_experience",
    "skills",
    "posted_date",
    "job_link",
    "description",
]
COMPANY_ORDER = ["capgemini", "hexaware", "pwc", "birlasoft", "eclerx"]
COMPANY_LABELS = {
    "capgemini": "Capgemini",
    "hexaware": "Hexaware",
    "pwc": "PwC",
    "birlasoft": "Birlasoft",
    "eclerx": "eClerx",
}
COMPANY_COMMANDS = {
    "capgemini": "Capgemini",
    "hexaware": "Hexaware",
    "pwc": "PwC",
    "birlasoft": "Birlasoft",
    "eclerx": "eClerx",
    "all": "all",
}
PALETTE = {
    "background": "#0B0F2B",
    "secondary": "#1A1F5A",
    "primary": "#3A43D6",
    "accent": "#8B8EFF",
    "secondary_text": "#D6D9FF",
    "text": "#F2F4FF",
}
CHART_COLORS = [
    PALETTE["primary"],
    PALETTE["accent"],
    PALETTE["secondary_text"],
    PALETTE["secondary"],
    PALETTE["text"],
]
SKILL_SPLIT_RE = re.compile(r"\s*[,;|\n]\s*")
EXPERIENCE_RE = re.compile(
    r"(?:(\d{1,2})\s*(?:-|–|to)\s*(\d{1,2})|(\d{1,2})\s*\+?)\s*(?:years?|yrs?)",
    re.I,
)
DATABASE_COMPAT_COLUMNS = REQUIRED_COLUMNS + [
    "company", "job_title", "experience_text", "posted", "date_posted", "job_url", "url",
]
COUNTRY_WORDS = {
    "india", "in", "ind", "united states", "usa", "us", "united kingdom", "uk",
    "canada", "australia", "singapore", "germany", "france", "remote",
}


def _project_paths():
    try:
        import config as project_config

        output_dir = Path(getattr(project_config, "OUTPUT_DIR", "") or "")
        db_value = Path(getattr(project_config, "DB_PATH", "jobs.db"))
        csv_value = Path(getattr(project_config, "MERGED_CSV", "all_jobs.csv"))
        table = str(getattr(project_config, "DB_TABLE", "jobs"))
    except Exception as exc:
        output_dir = Path("")
        db_value = Path("jobs.db")
        csv_value = Path("all_jobs.csv")
        table = "jobs"
        config_error = f"{type(exc).__name__}: {exc}"
    else:
        config_error = ""

    def resolve(value):
        if value.is_absolute():
            return value
        return (BASE_DIR / output_dir / value).resolve()

    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
        table = "jobs"
        config_error = config_error or "Configured database table name is invalid."
    return resolve(db_value), resolve(csv_value), table, config_error


DB_PATH, CSV_PATH, DB_TABLE, CONFIG_ERROR = _project_paths()
LOCK_PATH = Path(tempfile.gettempdir()) / (
    "job_scraper_dashboard_" +
    hashlib.sha256(str(BASE_DIR).encode("utf-8")).hexdigest()[:14] + ".lock"
)


def _empty_frame():
    frame = pd.DataFrame(columns=REQUIRED_COLUMNS)
    for column in REQUIRED_COLUMNS:
        frame[column] = frame[column].astype("object")
    frame["min_experience_num"] = pd.Series(dtype="float64")
    frame["max_experience_num"] = pd.Series(dtype="float64")
    frame["posted_at"] = pd.Series(dtype="datetime64[ns]")
    return frame


def _prepare_frame(frame):
    if frame is None:
        frame = pd.DataFrame()
    frame = frame.copy()
    original_columns = {str(column).strip().casefold(): column for column in frame.columns}
    aliases = {
        "company": "source",
        "job_title": "title",
        "job title": "title",
        "experience_text": "experience_text",
        "posted": "posted_date",
        "date_posted": "posted_date",
        "job_url": "job_link",
        "url": "job_link",
    }
    rename = {}
    for alias, target in aliases.items():
        original = original_columns.get(alias)
        if original is not None and target not in frame.columns:
            rename[original] = target
    frame = frame.rename(columns=rename)
    frame.columns = [str(column).strip() for column in frame.columns]
    legacy_experience = (
        frame["experience_text"].astype("string").fillna("")
        if "experience_text" in frame.columns
        else pd.Series("", index=frame.index, dtype="string")
    )
    for column in REQUIRED_COLUMNS:
        if column not in frame.columns:
            frame[column] = ""
    frame = frame[REQUIRED_COLUMNS]
    for column in REQUIRED_COLUMNS:
        frame[column] = frame[column].astype("string").fillna("").str.strip()

    def parse_experience(text):
        match = EXPERIENCE_RE.search(str(text or ""))
        if not match:
            return "", ""
        if match.group(1):
            return match.group(1), match.group(2)
        return match.group(3), ""

    missing_min = frame["min_experience"].eq("")
    missing_max = frame["max_experience"].eq("")
    parsed_experience = legacy_experience.apply(parse_experience)
    if missing_min.any():
        frame.loc[missing_min, "min_experience"] = [
            item[0] for item in parsed_experience.loc[missing_min]
        ]
    if missing_max.any():
        frame.loc[missing_max, "max_experience"] = [
            item[1] for item in parsed_experience.loc[missing_max]
        ]

    for column in ("source", "job_id"):
        frame[column] = frame[column].astype(str).str.strip()
    frame["source_key"] = frame["source"].str.casefold()
    frame["company"] = frame["source_key"].map(COMPANY_LABELS).fillna(
        frame["source"].replace("", "Unknown")
    )
    frame["min_experience_num"] = pd.to_numeric(
        frame["min_experience"], errors="coerce"
    )
    frame["max_experience_num"] = pd.to_numeric(
        frame["max_experience"], errors="coerce"
    )
    frame["posted_at"] = pd.to_datetime(frame["posted_date"], errors="coerce")
    frame["country_label"] = frame["country"].replace("", "Unknown")

    def fallback_key(row):
        if row["job_id"]:
            return f"{row['source_key']}|{row['job_id'].casefold()}"
        if row["job_link"]:
            return f"{row['source_key']}|{row['job_link'].casefold()}"
        return "|".join(
            (row["source_key"], row["title"].casefold(), row["location"].casefold(),
             row["posted_date"])
        )

    if frame.empty:
        frame["_unique_key"] = pd.Series(dtype="object")
    else:
        frame["_unique_key"] = frame.apply(fallback_key, axis=1)
    frame = frame.drop_duplicates("_unique_key", keep="last").reset_index(drop=True)
    return frame


def _read_csv(path):
    if not path.exists():
        return None, "CSV file not found."
    try:
        return pd.read_csv(path, dtype=str, encoding="utf-8-sig", keep_default_na=False), ""
    except (OSError, UnicodeError, pd.errors.ParserError) as exc:
        return None, f"CSV read failed: {type(exc).__name__}: {exc}"


def _read_database(path, table):
    if not path.exists():
        return None, "SQLite database file not found."
    connection = None
    try:
        connection = sqlite3.connect(str(path), timeout=5)
        available = {
            row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')
        }
        if not available:
            return None, f"SQLite table '{table}' is missing or has no columns."
        selected = [column for column in DATABASE_COMPAT_COLUMNS if column in available]
        if not selected:
            return pd.DataFrame(columns=REQUIRED_COLUMNS), ""
        quoted = ", ".join(f'"{column}"' for column in selected)
        result = pd.read_sql_query(f'SELECT {quoted} FROM "{table}"', connection)
        return result, ""
    except (OSError, sqlite3.Error, pd.errors.DatabaseError) as exc:
        return None, f"SQLite read failed: {type(exc).__name__}: {exc}"
    finally:
        if connection is not None:
            connection.close()


@st.cache_data(show_spinner=False, ttl=30)
def load_job_data(db_path, csv_path, table, db_mtime, csv_mtime):
    del db_mtime, csv_mtime
    database, db_error = _read_database(Path(db_path), table)
    csv_data, csv_error = _read_csv(Path(csv_path))

    database_frame = _prepare_frame(database) if database is not None else None
    csv_frame = _prepare_frame(csv_data) if csv_data is not None else None

    if database_frame is not None and not database_frame.empty:
        frame = database_frame
        source = "SQLite"
        if csv_frame is not None:
            db_keys = set(database_frame["_unique_key"])
            csv_keys = set(csv_frame["_unique_key"])
            if db_keys != csv_keys:
                sync_note = (
                    f"CSV/SQLite key difference: {len(db_keys - csv_keys)} database-only, "
                    f"{len(csv_keys - db_keys)} CSV-only."
                )
            else:
                sync_note = "CSV and SQLite job keys match."
        else:
            sync_note = csv_error
    elif csv_frame is not None and not csv_frame.empty:
        frame = csv_frame
        source = "CSV fallback"
        sync_note = "SQLite is missing or empty; displaying the available CSV records."
    elif database_frame is not None:
        frame = database_frame
        source = "SQLite"
        sync_note = "No job records are currently stored."
    elif csv_frame is not None:
        frame = csv_frame
        source = "CSV"
        sync_note = "No job records are currently stored."
    else:
        frame = _empty_frame()
        source = "Unavailable"
        sync_note = "; ".join(message for message in (db_error, csv_error) if message)
        if not sync_note:
            sync_note = "No database or CSV records are available."

    return frame, source, sync_note, db_error, csv_error


def _mtime_ns(path):
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def _location_cities(row):
    country = str(row.get("country", "")).strip().casefold()
    raw_location = str(row.get("location", "")).strip()
    parts = re.split(r"\s*[|,;]\s*", raw_location)
    output = []
    for part in parts:
        value = part.strip()
        if not value or value.casefold() in COUNTRY_WORDS or value.casefold() == country:
            continue
        if value.casefold() not in {item.casefold() for item in output}:
            output.append(value)
    return output


def _all_skills(frame):
    values = []
    for value in frame["skills"].astype(str):
        values.extend(
            skill.strip() for skill in SKILL_SPLIT_RE.split(value) if skill.strip()
        )
    return values


def _apply_filters(frame, filters):
    result = frame.copy()
    companies = filters["companies"]
    if companies:
        result = result[result["company"].isin(companies)]

    title_query = filters["title"].strip().casefold()
    if title_query:
        result = result[result["title"].str.casefold().str.contains(title_query, regex=False)]

    countries = filters["countries"]
    if countries:
        result = result[result["country_label"].isin(countries)]

    cities = filters["cities"]
    if cities:
        city_mask = result.apply(
            lambda row: bool(set(city.casefold() for city in _location_cities(row))
                             & set(city.casefold() for city in cities)),
            axis=1,
        )
        result = result[city_mask]

    skill = filters["skill"]
    if skill:
        skill_mask = result["skills"].str.casefold().str.contains(
            re.escape(skill.casefold()), regex=True
        )
        result = result[skill_mask]

    date_filter = filters["posted"]
    if date_filter == "Missing posted date":
        result = result[result["posted_at"].isna()]
    elif date_filter in ("Last 7 days", "Last 15 days", "Last 30 days"):
        days = int(date_filter.split()[1])
        cutoff = pd.Timestamp(date.today() - timedelta(days=days))
        result = result[
            result["posted_at"].notna()
            & (result["posted_at"] >= cutoff)
            & (result["posted_at"] <= pd.Timestamp(date.today()))
        ]
    elif date_filter == "Custom range":
        start, end = filters["custom_dates"]
        if start and end:
            result = result[
                result["posted_at"].notna()
                & (result["posted_at"].dt.date >= start)
                & (result["posted_at"].dt.date <= end)
            ]

    min_exp, max_exp = filters["experience"]
    if min_exp > 0 or max_exp < filters["experience_max"]:
        low_values = result["min_experience_num"].fillna(result["max_experience_num"])
        high_values = result["max_experience_num"].fillna(result["min_experience_num"])
        result = result[
            low_values.notna()
            & high_values.notna()
            & (high_values >= min_exp)
            & (low_values <= max_exp)
        ]
    return result.reset_index(drop=True)


def _style_fig(fig, height=360):
    if not PLOTLY_AVAILABLE or fig is None:
        return fig
    fig.update_layout(
        height=height,
        paper_bgcolor="rgba(11,15,43,0)",
        plot_bgcolor="rgba(26,31,90,0.20)",
        font={"color": PALETTE["secondary_text"], "family": "Inter, Segoe UI, sans-serif"},
        margin={"l": 10, "r": 10, "t": 28, "b": 10},
        legend={"bgcolor": "rgba(11,15,43,0)", "font": {"color": PALETTE["secondary_text"]}},
        hoverlabel={
            "bgcolor": PALETTE["secondary"],
            "bordercolor": PALETTE["accent"],
            "font": {"color": PALETTE["text"]},
        },
    )
    fig.update_xaxes(
        gridcolor="rgba(139,142,255,0.14)",
        zerolinecolor="rgba(139,142,255,0.18)",
        linecolor="rgba(139,142,255,0.24)",
        tickfont={"color": PALETTE["secondary_text"]},
    )
    fig.update_yaxes(
        gridcolor="rgba(139,142,255,0.14)",
        zerolinecolor="rgba(139,142,255,0.18)",
        linecolor="rgba(139,142,255,0.24)",
        tickfont={"color": PALETTE["secondary_text"]},
    )
    return fig


def _show_chart(fig, height=360):
    if PLOTLY_AVAILABLE and fig is not None:
        st.plotly_chart(
            _style_fig(fig, height),
            width="stretch",
            config={"displayModeBar": False, "responsive": True},
        )


def _company_counts(frame):
    counts = frame.groupby("source_key").size().to_dict()
    return pd.DataFrame({
        "Company": [COMPANY_LABELS[key] for key in COMPANY_ORDER],
        "Jobs": [int(counts.get(key, 0)) for key in COMPANY_ORDER],
        "Company key": COMPANY_ORDER,
    })


def _skills_frame(frame):
    rows = []
    for row in frame[["company", "skills", "_unique_key"]].to_dict("records"):
        unique_skills = {s.casefold(): s for s in
                         (part.strip() for part in SKILL_SPLIT_RE.split(row["skills"]))
                         if s}
        for skill in unique_skills.values():
            rows.append({
                "Company": row["company"],
                "Skill": skill,
                "Job key": row["_unique_key"],
            })
    return pd.DataFrame(rows, columns=["Company", "Skill", "Job key"])


def _experience_category(value):
    if pd.isna(value):
        return "Not specified"
    if value <= 2:
        return "0–2 years"
    if value <= 5:
        return "3–5 years"
    if value <= 10:
        return "6–10 years"
    return "11+ years"


def _company_date_availability(frame):
    counts = (
        frame.assign(DateStatus=frame["posted_at"].notna().map(
            {True: "Date available", False: "Date missing"}
        ))
        .groupby(["company", "DateStatus"])
        .size()
        .reset_index(name="Jobs")
    )
    return counts


def _section_title(title, subtitle=""):
    st.markdown(f'<div class="section-title">{title}</div>', unsafe_allow_html=True)
    if subtitle:
        st.markdown(f'<div class="section-subtitle">{subtitle}</div>', unsafe_allow_html=True)


def _empty_message(message="No records match the current filters."):
    st.markdown(
        f'<div class="empty-state"><span class="empty-symbol">◌</span>'
        f'<div>{message}</div></div>',
        unsafe_allow_html=True,
    )


def _chart_empty(frame):
    if frame.empty:
        _empty_message()
        return True
    return False


def _company_chart_data(frame):
    return _company_counts(frame)


def _kpi(label, value, icon, detail, variant):
    st.markdown(
        f'<div class="kpi-card {variant}">'
        f'<div class="kpi-top"><span class="kpi-icon">{icon}</span>'
        f'<span class="kpi-label">{label}</span></div>'
        f'<div class="kpi-value">{value:,}</div>'
        f'<div class="kpi-detail">{detail}</div></div>',
        unsafe_allow_html=True,
    )


def _header(source, sync_note, file_updated):
    left, refresh_col = st.columns([5.5, 1.25], vertical_alignment="center")
    with left:
        st.markdown(
            '<div class="eyebrow">JOB SCRAPER ANALYTICS</div>'
            '<div class="dashboard-title">Job Scraper Analytics Dashboard</div>'
            '<div class="dashboard-subtitle">A live view of your saved job intelligence '
            'across companies, skills, locations and posting activity.</div>',
            unsafe_allow_html=True,
        )
    with refresh_col:
        if st.button("↻  Refresh data", key="refresh_dashboard", width="stretch"):
            st.cache_data.clear()
            st.rerun()

    status_text = "Connected" if source in ("SQLite", "CSV fallback", "CSV") else "Unavailable"
    timestamp = file_updated.strftime("%d %b %Y · %H:%M") if file_updated else "Not available"
    a, b, c = st.columns([1.25, 1.8, 3.2], gap="medium")
    with a:
        st.markdown(
            f'<div class="status-chip"><span class="status-dot"></span>'
            f'{status_text} · {source}</div>',
            unsafe_allow_html=True,
        )
    with b:
        st.markdown(f'<div class="meta-chip">Last data update&nbsp; <b>{timestamp}</b></div>',
                    unsafe_allow_html=True)
    with c:
        st.markdown(f'<div class="meta-note">{sync_note}</div>', unsafe_allow_html=True)


def _sidebar_filters(frame):
    st.sidebar.markdown(
        '<div class="sidebar-brand"><div class="brand-mark">◈</div>'
        '<div><div class="brand-title">Job Scraper</div>'
        '<div class="brand-caption">ANALYTICS STUDIO</div></div></div>',
        unsafe_allow_html=True,
    )
    nav_items = [
        "Overview",
        "Company Analysis",
        "Skills Analysis",
        "Posted Date Analysis",
        "Job Listings",
        "Location Analysis",
        "Experience Analysis",
        "Run Scraper",
        "Settings / About",
    ]
    nav = st.sidebar.radio(
        "WORKSPACE",
        nav_items,
        index=0,
        key="dashboard_navigation",
        format_func=lambda item: {
            "Overview": "◉   Overview",
            "Company Analysis": "▦   Company Analysis",
            "Skills Analysis": "◇   Skills Analysis",
            "Posted Date Analysis": "◷   Posted Date Analysis",
            "Job Listings": "▤   Job Listings",
            "Location Analysis": "⌖   Location Analysis",
            "Experience Analysis": "↗   Experience Analysis",
            "Run Scraper": "▷   Run Scraper",
            "Settings / About": "⚙   Settings / About",
        }[item],
    )

    st.sidebar.markdown('<div class="sidebar-divider"></div>', unsafe_allow_html=True)
    st.sidebar.markdown('<div class="filter-heading">REFINE YOUR VIEW</div>',
                        unsafe_allow_html=True)
    city_options = sorted({
        city for row in frame[["location", "country"]].to_dict("records")
        for city in _location_cities(row)
    }, key=str.casefold)
    country_options = sorted(set(frame["country_label"].tolist()), key=str.casefold)
    skills_options = sorted(set(_all_skills(frame)), key=str.casefold)
    max_exp_value = pd.concat(
        [frame["min_experience_num"], frame["max_experience_num"]], ignore_index=True
    ).max()
    experience_max = max(1, int(max_exp_value) if pd.notna(max_exp_value) else 1)

    with st.sidebar.form("dashboard_filters"):
        companies = st.multiselect(
            "Company",
            [COMPANY_LABELS[key] for key in COMPANY_ORDER],
            default=[COMPANY_LABELS[key] for key in COMPANY_ORDER],
        )
        title_query = st.text_input("Job title contains")
        countries = st.multiselect(
            "Country", country_options, default=country_options
        )
        cities = st.multiselect("City / location", city_options)
        selected_skill = st.selectbox("Skill", ["All skills"] + skills_options)
        posted = st.selectbox(
            "Posted date",
            ["Any date", "Last 7 days", "Last 15 days", "Last 30 days",
             "Missing posted date", "Custom range"],
        )
        custom_dates = (None, None)
        if posted == "Custom range":
            picked = st.date_input(
                "Date range",
                value=(date.today() - timedelta(days=30), date.today()),
            )
            if isinstance(picked, (tuple, list)) and len(picked) == 2:
                custom_dates = (picked[0], picked[1])
            elif isinstance(picked, date):
                custom_dates = (picked, picked)
        experience = st.slider(
            "Experience range (years)",
            min_value=0,
            max_value=experience_max,
            value=(0, experience_max),
            step=1,
        )
        st.form_submit_button("Apply filters", width="stretch")

    filters = {
        "companies": companies,
        "title": title_query,
        "countries": countries,
        "cities": cities,
        "skill": "" if selected_skill == "All skills" else selected_skill,
        "posted": posted,
        "custom_dates": custom_dates,
        "experience": experience,
        "experience_max": experience_max,
    }
    return nav, filters


def _render_kpis(frame):
    total = len(frame)
    companies = int(frame["source_key"].nunique()) if total else 0
    unique = int(frame["_unique_key"].nunique()) if total else 0
    valid_dates = frame["posted_at"].notna()
    last_week = pd.Timestamp(date.today() - timedelta(days=7))
    recent = int((
        valid_dates
        & (frame["posted_at"] >= last_week)
        & (frame["posted_at"] <= pd.Timestamp(date.today()))
    ).sum())
    with_dates = int(valid_dates.sum())
    cards = [
        ("Total jobs", total, "▤", "Matching saved records", "kpi-indigo"),
        ("Companies", companies, "◈", "Represented in this view", "kpi-violet"),
        ("Unique jobs", unique, "◇", "After duplicate removal", "kpi-blue"),
        ("Last 7 days", recent, "◷", "Using recorded posted dates", "kpi-soft"),
        ("With posted date", with_dates, "✓", "Verified date values", "kpi-indigo"),
        ("Date unavailable", total - with_dates, "—", "No date recorded", "kpi-violet"),
    ]
    for start in range(0, len(cards), 3):
        cols = st.columns(3, gap="medium")
        for col, item in zip(cols, cards[start:start + 3]):
            with col:
                _kpi(*item)


def _render_overview(frame):
    _section_title("Overview", "A concise snapshot of the records selected by your filters.")
    _render_kpis(frame)
    if _chart_empty(frame):
        return
    left, right = st.columns([1.05, 1.4], gap="large")
    counts = _company_chart_data(frame)
    with left:
        st.markdown('<div class="chart-heading">Company share</div>', unsafe_allow_html=True)
        data = counts[counts["Jobs"] > 0]
        if PLOTLY_AVAILABLE and not data.empty:
            fig = px.pie(
                data, values="Jobs", names="Company", hole=0.70,
                color_discrete_sequence=CHART_COLORS,
            )
            fig.update_traces(
                textposition="inside", textinfo="percent",
                marker={"line": {"color": PALETTE["background"], "width": 3}},
                hovertemplate="%{label}<br>%{value} jobs · %{percent}<extra></extra>",
            )
            fig.update_layout(showlegend=True)
            _show_chart(fig, 340)
        elif not PLOTLY_AVAILABLE:
            st.bar_chart(data.set_index("Company")["Jobs"])
    with right:
        st.markdown('<div class="chart-heading">Company comparison</div>', unsafe_allow_html=True)
        if PLOTLY_AVAILABLE:
            fig = px.bar(
                counts, x="Company", y="Jobs", color="Company",
                color_discrete_sequence=CHART_COLORS,
                text="Jobs",
            )
            fig.update_traces(textposition="outside", marker_line_width=0)
            fig.update_layout(showlegend=False)
            _show_chart(fig, 340)
        else:
            st.bar_chart(counts.set_index("Company")["Jobs"])

    left, right = st.columns(2, gap="large")
    with left:
        st.markdown('<div class="chart-heading">Posting activity</div>', unsafe_allow_html=True)
        trend = frame.dropna(subset=["posted_at"]).groupby(
            frame["posted_at"].dropna().dt.date
        ).size().rename("Jobs").reset_index()
        if not trend.empty and PLOTLY_AVAILABLE:
            trend.columns = ["Date", "Jobs"]
            fig = px.area(
                trend, x="Date", y="Jobs",
                color_discrete_sequence=[PALETTE["accent"]],
            )
            fig.update_traces(line={"color": PALETTE["accent"], "width": 2},
                              fillcolor="rgba(139,142,255,0.20)")
            _show_chart(fig, 300)
        elif not PLOTLY_AVAILABLE and not trend.empty:
            trend.index = trend.iloc[:, 0]
            st.area_chart(trend["Jobs"])
        else:
            _empty_message("No valid posted dates in this filtered set.")
    with right:
        st.markdown('<div class="chart-heading">Posted date coverage</div>', unsafe_allow_html=True)
        availability = _company_date_availability(frame)
        if PLOTLY_AVAILABLE:
            fig = px.bar(
                availability, x="company", y="Jobs", color="DateStatus",
                barmode="stack",
                color_discrete_map={
                    "Date available": PALETTE["accent"],
                    "Date missing": PALETTE["secondary"],
                },
            )
            fig.update_layout(xaxis_title="", legend_title="")
            _show_chart(fig, 300)
        else:
            st.dataframe(availability, hide_index=True, width="stretch")


def _render_company_analysis(frame):
    _section_title("Company Analysis", "Compare volume, share and posted-date coverage.")
    counts = _company_chart_data(frame)
    total = counts["Jobs"].sum()
    counts["Share"] = counts["Jobs"].apply(lambda value: value / total * 100 if total else 0)
    counts["Share label"] = counts["Share"].map(lambda value: f"{value:.1f}%")
    left, right = st.columns([1, 1.25], gap="large")
    with left:
        st.markdown('<div class="chart-heading">Job share by company</div>', unsafe_allow_html=True)
        active = counts[counts["Jobs"] > 0]
        if active.empty:
            _empty_message()
        elif PLOTLY_AVAILABLE:
            fig = px.pie(active, values="Jobs", names="Company", hole=0.68,
                         color_discrete_sequence=CHART_COLORS)
            fig.update_traces(textinfo="label+percent",
                              marker={"line": {"color": PALETTE["background"], "width": 3}})
            _show_chart(fig, 380)
        else:
            st.bar_chart(active.set_index("Company")["Jobs"])
    with right:
        st.markdown('<div class="chart-heading">Company comparison</div>', unsafe_allow_html=True)
        if PLOTLY_AVAILABLE:
            fig = px.bar(counts, x="Jobs", y="Company", orientation="h",
                         color="Company", text="Share label",
                         color_discrete_sequence=CHART_COLORS)
            fig.update_layout(showlegend=False, yaxis={"categoryorder": "total ascending"})
            _show_chart(fig, 380)
        else:
            st.bar_chart(counts.set_index("Company")["Jobs"])
    st.markdown('<div class="chart-heading">Posted date availability by company</div>',
                unsafe_allow_html=True)
    if frame.empty:
        _empty_message()
    else:
        availability = _company_date_availability(frame)
        if PLOTLY_AVAILABLE:
            fig = px.bar(
                availability, x="company", y="Jobs", color="DateStatus", barmode="stack",
                color_discrete_map={
                    "Date available": PALETTE["accent"],
                    "Date missing": PALETTE["secondary"],
                },
                labels={"company": "Company"},
            )
            fig.update_layout(legend_title="")
            _show_chart(fig, 340)
        else:
            st.dataframe(availability, hide_index=True, width="stretch")
    st.dataframe(
        counts[["Company", "Jobs", "Share label"]].rename(columns={"Share label": "Share"}),
        hide_index=True,
        width="stretch",
    )


def _render_skills_analysis(frame):
    _section_title("Skills Analysis", "Demand signals are counted from each job’s recorded skills.")
    skills = _skills_frame(frame)
    if skills.empty:
        _empty_message("No recorded skills are available for the current filters.")
        return
    top = skills.groupby("Skill")["Job key"].nunique().nlargest(10).sort_values()
    left, right = st.columns([1.2, 1], gap="large")
    with left:
        st.markdown('<div class="chart-heading">Top 10 skills</div>', unsafe_allow_html=True)
        top_frame = top.rename("Jobs").reset_index()
        if PLOTLY_AVAILABLE:
            fig = px.bar(
                top_frame, x="Jobs", y="Skill", orientation="h",
                color="Jobs", color_continuous_scale=[
                    PALETTE["secondary"], PALETTE["primary"], PALETTE["accent"]
                ],
                text="Jobs",
            )
            fig.update_layout(coloraxis_showscale=False, yaxis={"categoryorder": "array",
                                                                "categoryarray": top.index})
            _show_chart(fig, 420)
        else:
            st.bar_chart(top_frame.set_index("Skill")["Jobs"])
    with right:
        st.markdown('<div class="chart-heading">Skill demand</div>', unsafe_allow_html=True)
        st.metric("Distinct skills", f"{skills['Skill'].nunique():,}")
        st.metric("Jobs with skills", f"{skills['Job key'].nunique():,}")
        st.markdown(
            '<div class="insight-card">Each skill is counted once per unique job. '
            'No skill values are inferred when the saved record has none.</div>',
            unsafe_allow_html=True,
        )

    company_skill = skills[skills["Skill"].isin(top.index)].groupby(
        ["Company", "Skill"]
    )["Job key"].nunique().reset_index(name="Jobs")
    st.markdown('<div class="chart-heading">Company-wise skill comparison</div>',
                unsafe_allow_html=True)
    if PLOTLY_AVAILABLE and not company_skill.empty:
        fig = px.bar(
            company_skill, x="Skill", y="Jobs", color="Company", barmode="group",
            color_discrete_sequence=CHART_COLORS,
        )
        fig.update_layout(xaxis_tickangle=-30)
        _show_chart(fig, 420)
    else:
        st.dataframe(company_skill, hide_index=True, width="stretch")


def _render_posted_analysis(frame):
    _section_title("Posted Date Analysis", "All date summaries use recorded dates only; blanks stay missing.")
    valid = frame.dropna(subset=["posted_at"]).copy()
    today = date.today()
    values = []
    for days in (7, 15, 30):
        cutoff = pd.Timestamp(today - timedelta(days=days))
        values.append(int((valid["posted_at"] >= cutoff).sum()))
    metrics = st.columns(4, gap="medium")
    for col, days, value in zip(metrics[:3], (7, 15, 30), values):
        with col:
            _kpi(f"Last {days} days", value, "◷", "From actual posted dates",
                 "kpi-indigo" if days != 15 else "kpi-violet")
    with metrics[3]:
        missing = int(frame["posted_at"].isna().sum())
        _kpi("Missing dates", missing, "—", "No date substituted", "kpi-blue")

    if valid.empty:
        _empty_message("No valid posted dates are available in this filtered set.")
    else:
        trend = valid.groupby(valid["posted_at"].dt.date).size().rename("Jobs").reset_index()
        trend.columns = ["Date", "Jobs"]
        st.markdown('<div class="chart-heading">Date-wise posting trend</div>',
                    unsafe_allow_html=True)
        if PLOTLY_AVAILABLE:
            fig = px.area(trend, x="Date", y="Jobs",
                          color_discrete_sequence=[PALETTE["accent"]])
            fig.update_traces(line={"color": PALETTE["accent"], "width": 2},
                              fillcolor="rgba(139,142,255,0.20)")
            _show_chart(fig, 350)
        else:
            st.area_chart(trend.set_index("Date")["Jobs"])

    st.markdown('<div class="chart-heading">Date availability by company</div>',
                unsafe_allow_html=True)
    if frame.empty:
        _empty_message()
    else:
        availability = _company_date_availability(frame)
        if PLOTLY_AVAILABLE:
            fig = px.bar(
                availability, x="company", y="Jobs", color="DateStatus", barmode="stack",
                color_discrete_map={
                    "Date available": PALETTE["accent"],
                    "Date missing": PALETTE["secondary"],
                },
            )
            fig.update_layout(legend_title="")
            _show_chart(fig, 340)
        else:
            st.dataframe(availability, hide_index=True, width="stretch")


def _render_locations(frame):
    _section_title("Location Analysis", "Country values come from saved records; city segments come from recorded locations.")
    if _chart_empty(frame):
        return
    left, right = st.columns(2, gap="large")
    country_counts = frame.groupby("country_label").size().sort_values(ascending=False)
    with left:
        st.markdown('<div class="chart-heading">Country-wise job distribution</div>',
                    unsafe_allow_html=True)
        country_frame = country_counts.rename("Jobs").reset_index()
        country_frame.columns = ["Country", "Jobs"]
        if PLOTLY_AVAILABLE:
            fig = px.bar(country_frame, x="Country", y="Jobs", color="Jobs",
                         color_continuous_scale=[PALETTE["secondary"], PALETTE["accent"]])
            fig.update_layout(coloraxis_showscale=False)
            _show_chart(fig, 330)
        else:
            st.bar_chart(country_frame.set_index("Country")["Jobs"])
    city_rows = []
    for row in frame[["location", "country"]].to_dict("records"):
        for city in _location_cities(row):
            city_rows.append(city)
    city_counts = pd.Series(city_rows, dtype="object").value_counts().head(15)
    with right:
        st.markdown('<div class="chart-heading">Top city / location mentions</div>',
                    unsafe_allow_html=True)
        if city_counts.empty:
            _empty_message("No city-level location text is available.")
        else:
            city_frame = city_counts.rename("Job mentions").sort_values().reset_index()
            city_frame.columns = ["Location", "Job mentions"]
            if PLOTLY_AVAILABLE:
                fig = px.bar(city_frame, x="Job mentions", y="Location", orientation="h",
                             color_discrete_sequence=[PALETTE["accent"]])
                _show_chart(fig, 360)
            else:
                st.bar_chart(city_frame.set_index("Location")["Job mentions"])
    st.markdown('<div class="chart-heading">Country and location summary</div>',
                unsafe_allow_html=True)
    st.dataframe(
        country_frame,
        hide_index=True,
        width="stretch",
    )


def _render_experience(frame):
    _section_title("Experience Analysis", "Distributions use recorded minimum and maximum experience values.")
    if frame.empty:
        _empty_message()
        return
    left, right = st.columns(2, gap="large")
    for col, column, title in (
        (left, "min_experience_num", "Minimum experience"),
        (right, "max_experience_num", "Maximum experience"),
    ):
        with col:
            st.markdown(f'<div class="chart-heading">{title}</div>', unsafe_allow_html=True)
            values = frame[column].dropna()
            if values.empty:
                _empty_message(f"No {title.lower()} values are recorded.")
            elif PLOTLY_AVAILABLE:
                chart_data = pd.DataFrame({title: values.astype(int)})
                fig = px.histogram(
                    chart_data, x=title, nbins=min(12, max(4, int(values.nunique()))),
                    color_discrete_sequence=[PALETTE["accent"]],
                )
                fig.update_traces(marker_line_color=PALETTE["background"], marker_line_width=1)
                _show_chart(fig, 320)
            else:
                st.bar_chart(values.value_counts().sort_index())

    st.markdown('<div class="chart-heading">Experience range categories</div>',
                unsafe_allow_html=True)
    category_source = frame.copy()
    category_source["Experience category"] = category_source[
        "min_experience_num"
    ].fillna(category_source["max_experience_num"]).apply(_experience_category)
    categories = category_source.groupby(
        ["company", "Experience category"]
    ).size().reset_index(name="Jobs")
    if PLOTLY_AVAILABLE:
        fig = px.bar(
            categories, x="Experience category", y="Jobs", color="company",
            barmode="group", color_discrete_sequence=CHART_COLORS,
            category_orders={"Experience category": [
                "0–2 years", "3–5 years", "6–10 years", "11+ years", "Not specified"
            ]},
        )
        fig.update_layout(legend_title="")
        _show_chart(fig, 360)
    else:
        st.dataframe(categories, hide_index=True, width="stretch")

    company_exp = category_source.groupby("company").agg(
        Jobs=("job_id", "size"),
        With_minimum=("min_experience_num", "count"),
        With_maximum=("max_experience_num", "count"),
        Average_minimum=("min_experience_num", "mean"),
        Average_maximum=("max_experience_num", "mean"),
    ).reset_index()
    st.markdown('<div class="chart-heading">Company-wise experience coverage</div>',
                unsafe_allow_html=True)
    st.dataframe(company_exp.round(1), hide_index=True, width="stretch")


def _render_listings(frame):
    _section_title("Job Listings", "Search and filter in the sidebar; click table headers to sort.")
    if frame.empty:
        _empty_message()
        return
    page_size = st.selectbox("Rows per page", [10, 25, 50], index=0)
    pages = max(1, (len(frame) + page_size - 1) // page_size)
    key = "job_listing_page"
    current = min(max(1, int(st.session_state.get(key, 1))), pages)
    page_number = st.number_input(
        "Page", min_value=1, max_value=pages, value=current, step=1,
        key=key,
    )
    start = (int(page_number) - 1) * page_size
    page = frame.iloc[start:start + page_size].copy()
    display = pd.DataFrame({
        "Company": page["company"],
        "Job Title": page["title"],
        "Location": page["location"],
        "Country": page["country_label"],
        "Posted Date": page["posted_at"].dt.strftime("%Y-%m-%d").fillna(""),
        "Experience": page.apply(
            lambda row: (
                f"{row['min_experience'] or '?'}–{row['max_experience'] or '?'} years"
                if row["min_experience"] or row["max_experience"] else "Not specified"
            ), axis=1
        ),
        "Skills": page["skills"],
        "Job URL": page["job_link"],
    })
    column_config = None
    if hasattr(st, "column_config") and hasattr(st.column_config, "LinkColumn"):
        column_config = {
            "Job URL": st.column_config.LinkColumn("Job URL", display_text="Open job ↗")
        }
    st.dataframe(
        display,
        hide_index=True,
        width="stretch",
        height=min(620, 42 * (len(display) + 1)),
        column_config=column_config,
    )
    st.caption(f"Showing {start + 1:,}–{min(start + len(page), len(frame)):,} "
               f"of {len(frame):,} matching records.")

    if not page.empty:
        options = {
            f"{row['title'] or 'Untitled job'} · {row['company']} · {row['job_id']}":
            row
            for row in page.to_dict("records")
        }
        selected = st.selectbox("Expand a job description", list(options))
        row = options[selected]
        with st.expander("Job description and record details", expanded=True):
            if row["job_link"]:
                st.link_button("Open official job page", row["job_link"])
            st.markdown(f"**Location:** {row['location'] or 'Not specified'}")
            st.markdown(f"**Skills:** {row['skills'] or 'Not specified'}")
            description = row["description"] or "No description was saved for this job."
            st.write(description)


def _pid_is_running(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except (ValueError, ProcessLookupError, OSError):
        return False


def _read_lock():
    try:
        payload = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError):
        try:
            if time.time() - LOCK_PATH.stat().st_mtime > 15:
                LOCK_PATH.unlink(missing_ok=True)
            else:
                return {
                    "pid": os.getpid(),
                    "company": "Scraper starting",
                    "log_path": "",
                }
        except OSError:
            pass
        return None
    if not _pid_is_running(payload.get("pid")):
        try:
            LOCK_PATH.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    return payload


def _release_lock(pid):
    payload = _read_lock()
    if payload and int(payload.get("pid", -1)) == int(pid):
        try:
            LOCK_PATH.unlink(missing_ok=True)
        except OSError:
            pass


def _tail_log(path, limit=12000):
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - limit))
            return handle.read().decode("utf-8", errors="replace")
    except OSError:
        return "Scraper log is not available yet."


def _start_scraper(company_key):
    try:
        descriptor = os.open(str(LOCK_PATH), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        active = _read_lock()
        if active:
            return False, f"{active.get('company', 'A scraper')} run is already active."
        return False, "A scraper lock is being initialized. Refresh and try again."
    except OSError as exc:
        return False, f"Could not create the scraper lock: {exc}"

    log_path = Path(tempfile.gettempdir()) / (
        f"job_scraper_{hashlib.sha256(str(BASE_DIR).encode()).hexdigest()[:10]}_"
        f"{int(time.time())}.log"
    )
    command = [
        sys.executable,
        "-u",
        str(BASE_DIR / "job_scraper.py"),
        COMPANY_COMMANDS[company_key],
    ]
    process = None
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as lock_file:
            lock_file.write(json.dumps({
                "pid": os.getpid(),
                "company": COMPANY_LABELS.get(company_key, "All five companies"),
                "log_path": str(log_path),
            }))
            lock_file.flush()
        with open(log_path, "w", encoding="utf-8", errors="replace") as log_file:
            process = subprocess.Popen(
                command,
                cwd=str(BASE_DIR),
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        payload = {
            "pid": process.pid,
            "company": COMPANY_LABELS.get(company_key, "All five companies"),
            "log_path": str(log_path),
            "started_at": datetime.now().isoformat(timespec="seconds"),
        }
        LOCK_PATH.write_text(json.dumps(payload), encoding="utf-8")
        st.session_state["scraper_process"] = process
        st.session_state["scraper_log_path"] = str(log_path)
        st.session_state["scraper_company"] = payload["company"]
        st.session_state["scraper_finished"] = None
        return True, f"Started {payload['company']} scraper."
    except (OSError, subprocess.SubprocessError) as exc:
        cleanup_error = ""
        if process is not None and process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=5)
            except (OSError, subprocess.SubprocessError):
                try:
                    process.kill()
                    process.wait(timeout=5)
                except (OSError, subprocess.SubprocessError) as stop_exc:
                    cleanup_error = f"; also failed to stop launched process: {stop_exc}"
        if cleanup_error and process is not None:
            try:
                LOCK_PATH.write_text(json.dumps({
                    "pid": process.pid,
                    "company": COMPANY_LABELS.get(company_key, "All five companies"),
                    "log_path": str(log_path),
                }), encoding="utf-8")
            except OSError as lock_exc:
                cleanup_error += f"; failed to preserve the process lock: {lock_exc}"
        else:
            try:
                LOCK_PATH.unlink(missing_ok=True)
            except OSError:
                pass
            try:
                log_path.unlink(missing_ok=True)
            except OSError:
                pass
        message = f"Could not start the scraper: {type(exc).__name__}: {exc}"
        return False, message + cleanup_error


def _render_scraper_status():
    process = st.session_state.get("scraper_process")
    if process is not None:
        return_code = process.poll()
        if return_code is not None:
            _release_lock(process.pid)
            st.session_state["scraper_process"] = None
            st.session_state["scraper_finished"] = {
                "return_code": return_code,
                "company": st.session_state.get("scraper_company", "Scraper"),
            }
            st.cache_data.clear()

    lock = _read_lock()
    if lock:
        st.markdown(
            f'<div class="running-banner"><span class="running-dot"></span>'
            f'<b>{lock.get("company", "Scraper")} is running</b>'
            '<span class="running-caption">Live process output is shown below.</span></div>'
            '<div class="indeterminate-track"><div class="indeterminate-bar"></div></div>',
            unsafe_allow_html=True,
        )
        st.code(_tail_log(lock.get("log_path", "")) or "Waiting for scraper output…",
                language="text")
    else:
        finished = st.session_state.get("scraper_finished")
        if finished:
            if finished["return_code"] == 0:
                st.success(f"{finished['company']} scraper finished successfully.")
            else:
                st.error(
                    f"{finished['company']} scraper exited with code "
                    f"{finished['return_code']}. See its output below."
                )
            log_path = st.session_state.get("scraper_log_path", "")
            if log_path:
                st.code(_tail_log(log_path), language="text")
        else:
            st.info("No dashboard-launched scraper is currently running.")


def _render_run_scraper():
    _section_title("Run Scraper", "Start the existing project scraper without changing its collection logic.")
    st.markdown(
        '<div class="insight-card">The dashboard starts the existing '
        '<code>job_scraper.py</code> command. A project-scoped lock prevents a second '
        'dashboard run from launching while one is active. Saved records remain managed '
        'by the scraper’s existing CSV and SQLite upsert logic.</div>',
        unsafe_allow_html=True,
    )
    with st.form("run_scraper_form"):
        company = st.selectbox(
            "Company to scrape",
            options=COMPANY_ORDER + ["all"],
            format_func=lambda value: (
                "All five companies" if value == "all" else COMPANY_LABELS[value]
            ),
        )
        submitted = st.form_submit_button("▷  Run scraper", width="stretch")
    if submitted:
        started, message = _start_scraper(company)
        (st.success if started else st.warning)(message)

    lock = _read_lock()
    fragment = getattr(st, "fragment", None)
    if fragment:
        fragment(run_every=2 if lock or st.session_state.get("scraper_process") else None)(
            _render_scraper_status
        )()
    else:
        _render_scraper_status()


def _render_about(frame, source, sync_note, db_error, csv_error):
    _section_title("Settings / About", "Data-source status and project integration details.")
    left, right = st.columns(2, gap="large")
    with left:
        st.markdown('<div class="chart-heading">Project data</div>', unsafe_allow_html=True)
        st.write(f"**Primary database:** `{DB_PATH}`")
        st.write(f"**CSV source / fallback:** `{CSV_PATH}`")
        st.write(f"**SQLite table:** `{DB_TABLE}`")
        st.write(f"**Loaded source:** {source}")
        st.write(f"**Rows after duplicate removal:** {len(frame):,}")
        st.write(f"**Companies currently represented:** {frame['company'].nunique():,}")
    with right:
        st.markdown('<div class="chart-heading">Integrity and diagnostics</div>',
                    unsafe_allow_html=True)
        st.write(sync_note)
        if CONFIG_ERROR:
            st.warning(f"Could not fully read config.py: {CONFIG_ERROR}")
        if db_error:
            st.caption(db_error)
        if csv_error:
            st.caption(csv_error)
        st.write(f"**Plotly charts:** {'Available' if PLOTLY_AVAILABLE else 'Fallback charts'}")
        st.write("**Date handling:** Missing dates remain blank and are not replaced.")
        st.write("**Deduplication key:** source + job ID (with link/title fallback when absent).")

    st.markdown('<div class="chart-heading">Company coverage</div>', unsafe_allow_html=True)
    counts = _company_chart_data(frame)
    st.dataframe(counts[["Company", "Jobs"]], hide_index=True, width="stretch")
    st.markdown(
        '<div class="footer-note">Job Scraper Analytics · Indigo Night · '
        'Built from your local saved job records.</div>',
        unsafe_allow_html=True,
    )


def _apply_theme():
    st.markdown(
        """
        <style>
        :root {
          --ink: #0B0F2B;
          --indigo: #1A1F5A;
          --royal: #3A43D6;
          --glow: #8B8EFF;
          --muted: #D6D9FF;
          --paper: #F2F4FF;
        }
        html, body, [data-testid="stAppViewContainer"] {
          background:
            radial-gradient(ellipse at 82% 0%, rgba(58,67,214,0.20), transparent 34%),
            linear-gradient(145deg, #0B0F2B 10%, #1A1F5A 55%, #0B0F2B 100%);
          color: #F2F4FF;
        }
        [data-testid="stHeader"] { background: rgba(11,15,43,0.78); }
        [data-testid="stMain"] { background: transparent; }
        [data-testid="stSidebar"] {
          background: linear-gradient(180deg, #1A1F5A 0%, #1A1F5A 62%, #0B0F2B 100%);
          border-right: 1px solid rgba(139,142,255,0.22);
        }
        [data-testid="stSidebar"] * { color: #F2F4FF; }
        [data-testid="stSidebar"] [data-testid="stRadio"] label {
          border-radius: 12px;
          padding: 0.4rem 0.55rem;
          transition: background 160ms ease, transform 160ms ease;
        }
        [data-testid="stSidebar"] [data-testid="stRadio"] label:hover {
          background: rgba(139,142,255,0.14);
          transform: translateX(2px);
        }
        [data-testid="stSidebar"] input[type="radio"] { accent-color: #8B8EFF; }
        [data-testid="stSidebar"] input[type="range"],
        [data-testid="stSidebar"] input[type="checkbox"] { accent-color: #8B8EFF; }
        [data-testid="stSidebar"] [data-testid="stMultiSelect"] [data-tag] {
          background-color: #8B8EFF !important;
          border: 1px solid rgba(139,142,255,0.65);
          color: #0B0F2B !important;
        }
        [data-testid="stSidebar"] [data-testid="stMultiSelect"] [data-tag] > span,
        [data-testid="stSidebar"] [data-testid="stMultiSelect"] [data-tag] button {
          color: #0B0F2B !important;
        }
        [data-testid="stSidebar"] [data-testid="stSlider"] [data-rac][style*="left"] {
          background: #8B8EFF !important;
        }
        [data-testid="stSidebar"] [data-testid="stRadio"] label:has(input:checked) {
          background: linear-gradient(90deg, rgba(58,67,214,0.38), rgba(139,142,255,0.10));
          border-left: 3px solid #8B8EFF;
        }
        [data-testid="stSidebar"] [data-testid="stRadioOption"][data-selected="true"]
          > div > div:first-child {
          background: #8B8EFF !important;
        }
        [data-testid="stSidebar"] [data-testid="stRadioOption"][data-selected="true"]
          > div > div:first-child > div:first-child {
          background: #F2F4FF !important;
        }
        .block-container { max-width: 1540px; padding-top: 1.4rem; padding-bottom: 3rem; }
        h1, h2, h3, p, label, [data-testid="stMarkdownContainer"] {
          color: #F2F4FF;
        }
        a:link, a:visited { color: #8B8EFF; }
        a:hover { color: #F2F4FF; }
        .eyebrow, .filter-heading {
          color: #8B8EFF; font-size: 0.72rem; font-weight: 800;
          letter-spacing: 0.16em; margin-bottom: 0.38rem;
        }
        .dashboard-title {
          color: #F2F4FF; font-size: clamp(2rem, 3.3vw, 3.1rem);
          line-height: 1.08; font-weight: 800; letter-spacing: -0.045em;
        }
        .dashboard-subtitle {
          color: #D6D9FF; font-size: 0.98rem; margin-top: 0.55rem;
          max-width: 780px; line-height: 1.55;
        }
        .sidebar-brand {
          display: flex; align-items: center; gap: 0.75rem;
          padding: 0.35rem 0 1.2rem;
        }
        .brand-mark {
          width: 44px; height: 44px; border-radius: 14px; display: grid;
          place-items: center; color: #F2F4FF; font-size: 1.45rem;
          background: linear-gradient(140deg, #3A43D6, #8B8EFF);
          box-shadow: 0 0 24px rgba(139,142,255,0.32);
        }
        .brand-title { color: #F2F4FF; font-size: 1.06rem; font-weight: 800; }
        .brand-caption { color: #D6D9FF; font-size: 0.62rem; letter-spacing: 0.14em; }
        .sidebar-divider { height: 1px; background: rgba(214,217,255,0.18); margin: 0.5rem 0 1.15rem; }
        .filter-heading { margin: 0.85rem 0 0.65rem; }
        .status-chip, .meta-chip, .meta-note {
          display: inline-flex; align-items: center; min-height: 34px;
          padding: 0.45rem 0.7rem; border-radius: 999px;
          background: rgba(26,31,90,0.72); border: 1px solid rgba(139,142,255,0.24);
          color: #D6D9FF; font-size: 0.76rem;
        }
        .status-dot, .running-dot {
          display: inline-block; width: 8px; height: 8px; margin-right: 0.5rem;
          border-radius: 50%; background: #8B8EFF;
          box-shadow: 0 0 11px rgba(139,142,255,0.8);
        }
        .meta-chip b { color: #F2F4FF; margin-left: 0.25rem; }
        .meta-note { border-color: transparent; background: transparent; }
        .meta-note { display: flex; gap: 0.28rem; flex-wrap: wrap; }
        .section-title {
          color: #F2F4FF; font-size: 1.55rem; line-height: 1.2;
          font-weight: 780; margin: 1.65rem 0 0.25rem; letter-spacing: -0.025em;
        }
        .section-subtitle { color: #D6D9FF; margin-bottom: 1rem; font-size: 0.88rem; }
        .chart-heading { color: #F2F4FF; font-size: 1rem; font-weight: 700; margin: 0.7rem 0 0.25rem; }
        .kpi-card {
          position: relative; overflow: hidden; min-height: 145px;
          padding: 1rem 1.05rem 0.9rem; margin: 0.35rem 0 0.85rem;
          border-radius: 18px; border: 1px solid rgba(139,142,255,0.25);
          box-shadow: 0 12px 30px rgba(11,15,43,0.36);
          transition: transform 170ms ease, border-color 170ms ease, box-shadow 170ms ease;
        }
        .kpi-card:hover {
          transform: translateY(-3px); border-color: rgba(139,142,255,0.68);
          box-shadow: 0 16px 38px rgba(58,67,214,0.24);
        }
        .kpi-indigo { background: linear-gradient(135deg, rgba(58,67,214,0.50), rgba(26,31,90,0.76)); }
        .kpi-violet { background: linear-gradient(135deg, rgba(139,142,255,0.26), rgba(26,31,90,0.84)); }
        .kpi-blue { background: linear-gradient(135deg, rgba(26,31,90,0.90), rgba(58,67,214,0.30)); }
        .kpi-soft { background: linear-gradient(135deg, rgba(139,142,255,0.20), rgba(58,67,214,0.33)); }
        .kpi-top { display: flex; align-items: center; gap: 0.55rem; }
        .kpi-icon {
          width: 30px; height: 30px; display: grid; place-items: center;
          border-radius: 10px; color: #F2F4FF; font-size: 1rem;
          background: rgba(139,142,255,0.22);
        }
        .kpi-label { color: #D6D9FF; font-size: 0.76rem; font-weight: 650; }
        .kpi-value { color: #F2F4FF; font-size: 2rem; line-height: 1.08; font-weight: 800; margin-top: 0.7rem; }
        .kpi-detail { color: #D6D9FF; font-size: 0.7rem; margin-top: 0.25rem; }
        .insight-card, .empty-state {
          background: linear-gradient(135deg, rgba(26,31,90,0.76), rgba(58,67,214,0.16));
          border: 1px solid rgba(139,142,255,0.23); border-radius: 16px;
          padding: 1rem 1.1rem; color: #D6D9FF; line-height: 1.55;
        }
        .empty-state { text-align: center; padding: 2.2rem 1rem; margin: 0.5rem 0 1rem; }
        .empty-symbol { color: #8B8EFF; display: block; font-size: 1.8rem; margin-bottom: 0.35rem; }
        .running-banner {
          display: flex; align-items: center; gap: 0.35rem;
          border: 1px solid rgba(139,142,255,0.4); background: rgba(26,31,90,0.68);
          border-radius: 14px; padding: 0.8rem 1rem; color: #F2F4FF;
        }
        .running-caption { margin-left: auto; color: #D6D9FF; font-size: 0.78rem; }
        .indeterminate-track {
          height: 5px; background: rgba(139,142,255,0.16); overflow: hidden;
          border-radius: 99px; margin: 0.65rem 0 0.85rem;
        }
        .indeterminate-bar {
          width: 38%; height: 100%; border-radius: 99px;
          background: linear-gradient(90deg, #3A43D6, #8B8EFF);
          animation: dashboard-progress 1.35s ease-in-out infinite alternate;
        }
        @keyframes dashboard-progress { from { transform: translateX(-8%); } to { transform: translateX(175%); } }
        .footer-note { color: #D6D9FF; border-top: 1px solid rgba(139,142,255,0.2); margin-top: 2rem; padding-top: 1rem; font-size: 0.75rem; }
        div.stButton > button, div.stFormSubmitButton > button,
        div[data-testid="stFormSubmitButton"] button {
          color: #F2F4FF; background: linear-gradient(110deg, #3A43D6, #3A43D6);
          border: 1px solid rgba(139,142,255,0.52); border-radius: 12px;
          transition: transform 150ms ease, box-shadow 150ms ease;
          box-shadow: 0 7px 20px rgba(58,67,214,0.22);
        }
        div.stButton > button:hover, div[data-testid="stFormSubmitButton"] button:hover {
          transform: translateY(-1px); box-shadow: 0 10px 24px rgba(139,142,255,0.26);
          border-color: #8B8EFF; color: #F2F4FF;
        }
        [data-testid="stDataFrame"], [data-testid="stTable"] {
          border: 1px solid rgba(139,142,255,0.2); border-radius: 13px; overflow: hidden;
        }
        [data-testid="stExpander"] {
          background: rgba(26,31,90,0.34); border: 1px solid rgba(139,142,255,0.2);
          border-radius: 13px;
        }
        [data-baseweb="select"] > div, [data-baseweb="input"] > div,
        [data-testid="stNumberInput"] input {
          background: rgba(26,31,90,0.56); border-color: rgba(139,142,255,0.3);
          color: #F2F4FF;
        }
        @media (max-width: 850px) {
          .block-container { padding-left: 1rem; padding-right: 1rem; }
          .dashboard-title { font-size: 2rem; }
          .running-caption { display: none; }
          .kpi-card { min-height: 132px; padding: 0.8rem; }
          .kpi-value { font-size: 1.65rem; }
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


def main():
    _apply_theme()
    db_mtime = _mtime_ns(DB_PATH)
    csv_mtime = _mtime_ns(CSV_PATH)
    frame, source, sync_note, db_error, csv_error = load_job_data(
        str(DB_PATH), str(CSV_PATH), DB_TABLE, db_mtime, csv_mtime
    )
    file_path = DB_PATH if source == "SQLite" else CSV_PATH
    try:
        file_updated = datetime.fromtimestamp(file_path.stat().st_mtime)
    except OSError:
        file_updated = None

    _header(source, sync_note, file_updated)
    if CONFIG_ERROR:
        st.warning(f"Project settings could not be fully loaded: {CONFIG_ERROR}")
    if source == "Unavailable":
        st.error("No readable job database or CSV was found. Check the paths shown in Settings / About.")
    elif db_error and source != "CSV fallback":
        st.warning(db_error)

    nav, filters = _sidebar_filters(frame)
    filtered = _apply_filters(frame, filters)
    st.markdown(
        f'<div class="meta-note">Showing <b>{len(filtered):,}</b> of '
        f'<b>{len(frame):,}</b> unique saved jobs after filters.</div>',
        unsafe_allow_html=True,
    )

    if nav == "Overview":
        _render_overview(filtered)
    elif nav == "Company Analysis":
        _render_company_analysis(filtered)
    elif nav == "Skills Analysis":
        _render_skills_analysis(filtered)
    elif nav == "Posted Date Analysis":
        _render_posted_analysis(filtered)
    elif nav == "Job Listings":
        _render_listings(filtered)
    elif nav == "Location Analysis":
        _render_locations(filtered)
    elif nav == "Experience Analysis":
        _render_experience(filtered)
    elif nav == "Run Scraper":
        _render_run_scraper()
    else:
        _render_about(frame, source, sync_note, db_error, csv_error)


main()
