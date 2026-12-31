"""
OBMS Financial Explorer v3
NM PED · School Budget Bureau
Reads parquet files from Google Drive (extracted from OBMS SSAS cubes via XMLA)

Tabs:
  1. Overview        – Executive snapshot per entity
  2. Budget Authority – Revenue & expenditure budget detail, BAR analysis, CSV export
  3. Actuals          – Quarterly actuals with full OBMS string (incl. Location), CSV export
  4. Salary & Benefits – FTE analysis, job class breakdown, contracted services

Design pass (Jul 2026): restyled to match the Contacts app's "institutional
  clarity" language — teal as the structural accent, gold as hairline
  dividers, coral reserved for alert states, light-yellow panels retired,
  de-emojified labels, serif masthead.

Under-the-hood pass (Jul 2026): performance + maintainability. Analytics
  outputs unchanged; the changes are:
  - Google Drive registry now reads gdrive_manifest.json (sitting next to
    this file) when present, falling back to the embedded dict. New fiscal
    years become a JSON edit, not a code edit.
  - Parquet loads download once via urllib, read the file's schema, and
    materialize ONLY the columns the app uses — lower peak memory.
  - Per-fiscal-year concat + dtype prep is cached with st.cache_resource,
    so reruns (every widget click) reuse the in-memory frames instead of
    re-concatenating. These shared frames are treated as READ-ONLY:
    downstream code only filters/copies, never mutates them in place.
  - OBMS dimension columns are cast to pandas Categoricals after concat —
    large memory savings and faster groupbys. Every groupby in the app now
    passes observed=True (REQUIRED with categoricals: the default would
    emit the full cartesian product of category combinations).
  - fillna after merges goes through fillna_numeric(), which fills only
    numeric columns (calling .fillna(0) on a categorical column raises).
  - Excel bytes for download buttons are cached instead of being rebuilt
    on every rerun.
  - Export builders accept raw=True to emit unformatted numeric values
    (toggle in each export section) for downstream pivoting/analysis;
    default remains the accounting format.
  - Budget-vs-actuals aggregation is factored into budget_vs_actuals(),
    shared by the Budget Authority and Actuals tabs so the over-authority
    flag logic can't drift between them.

Report Builder (Jul 2026): new tab. Compose a report from any combination
  of row dimensions (including Budget Entity, for statewide comparisons)
  and measures from both the budget and actuals sides, with derived
  Available Balance and Burn %. Optional totals row and raw/formatted
  export. (Saved report definitions were retired in Phase 2 — see below.)

Trends (Jul 2026): new tab. Multi-year view scoped by the sidebar entity,
  with its own year-range slider and actuals-period control (fixed quarter
  or latest-per-year). Never holds multiple years of line-level data:
  each year is downloaded once, reduced to small per-year summary frames
  (get_fy_summary, cached 24h), and the full frame is discarded — so a
  20-year statewide trend costs megabytes, not gigabytes. Headline
  revenue/expenditure and FTE trends, fund/function breakdown lines, and
  a numeric trend table with YoY, exportable to CSV/Excel.

Exceptions (Jul 2026): new tab, second in the nav. Statewide compliance
  sweep for the sidebar's FY + period (entity selection deliberately
  ignored): function-level over-authority (the NMAC line, including
  spending against zero loaded authority), non-reimbursable cash-deficit
  funds, and entities with a budget but no actuals submitted for the
  period. Per-list CSVs plus a combined three-sheet workbook. Half-cent
  tolerance keeps float dust from flagging phantom exceptions.

Phase 1 polish (Oct 2026): sidebar Entity / Period / Status now stick
  across fiscal-year changes (sticky_selectbox / sticky_radio: preference
  kept in session_state, written only by on_change). Exceptions respects
  the sidebar entity + status instead of always running statewide. Cash
  deficit list covers ALL funds with a Fund Class column (unmapped prefixes
  labeled "Unclassified" instead of silently dropped). Gauge formulas are
  captioned. Report Builder warns, with a row-count funnel, when actuals
  come back empty; "All" status never filters; sidebar shows when data was
  actually pulled.

Monthly reporters (Dec 2026): picking a quarter now includes entities that
  file monthly, using their latest month for YTD / Encumbrance / FTE and the
  sum of months for Period Amount (select_period). Before, they dropped out
  of every quarterly total. Trends follows the same rule. A note under the
  title names the months used and who is behind.

Phase 2 (Oct 2026): bookmarkable views. The URL query string now carries
  the sidebar (fy, e, p, s), the tab, and the full Report Builder setup
  (d, m, at, tot, raw, f_<dim>), read once when a session starts and
  rewritten every rerun. A bookmark is the saved report: private to the
  bookmark owner, survives Space rebuilds, shareable by link. This replaces
  report_definitions.json, which lived on the Space's disk — shared by
  every visitor and wiped on every rebuild. Row dimensions reorder with
  ◀ ▶ buttons. Report Builder settings and filters now survive switching
  tabs, and filter values a fiscal year doesn't have are dropped quietly.

Phase 3 (Nov 2026): drill-down. Report Builder is renamed PODhoc and moved
  to the second tab (old ?tab=Report Builder bookmarks still open it).
  Report tables now hold real numbers and let the browser format them, so
  clicking a column header sorts by value — they used to hold formatted
  text, which sorts character by character ("$999.99" above
  "$998,870.31"). Downloads keep the accounting-string format. Overview
  gains a By Budget Entity table (statewide scope); Actuals' Spend
  Distribution can group by Budget Entity; and clicking a row in those
  tables opens a drill-down panel with a one-click hand-off to PODhoc.
"""

import streamlit as st
import pandas as pd
try:
    pd.set_option("mode.string_storage", "python")
except Exception:
    pass
import plotly.express as px
import plotly.graph_objects as go
from io import BytesIO
from datetime import datetime
import json
import urllib.request
import numpy as np
import base64
from pathlib import Path
from PIL import Image

# ── Page Config ──────────────────────────────────────────────────────────────
st.set_page_config(
    page_title="OBMS Financial Explorer",
    layout="wide",
    initial_sidebar_state="expanded"
)

# ── Brand CSS (NMPED palette — institutional-clarity pass) ──────────────────
# PED brand palette
#   Primary teal: #245d62   Dark teal: #1a474b
#   Gold:         #edc872   Coral:     #c64c43 (reserved strictly for alerts)
#   (Light yellow #fef0c3 intentionally retired from panels — matches
#    Contacts app. Kept full-width layout rather than the Contacts app's
#    1180px max-width: dense tables and charts here earn the horizontal room.)
st.markdown("""
<style>
/* Layout */
.block-container { padding-top: 1.1rem !important; }

/* Headings */
h1, h2, h3, h4 { color: #245d62; font-weight: 600; }

/* Custom masthead */
.ped-eyebrow {
    font-size: 11px; letter-spacing: .12em; text-transform: uppercase;
    color: #7a8a86; font-weight: 600;
}
.ped-title {
    font-family: Georgia, "Times New Roman", serif;
    font-size: 2rem; color: #245d62; font-weight: 600;
    margin: .15rem 0 .35rem; line-height: 1.1;
}
.ped-context { font-size: 13px; color: #8a8a82; margin-bottom: .55rem; }
.ped-rule { display: flex; height: 3px; margin-bottom: 1.1rem; }
.ped-rule .g { width: 46px; background: #edc872; }
.ped-rule .t { flex: 1; background: #245d62; }

/* Metrics — white card with hairline border (yellow panel retired) */
.stMetric, [data-testid="stMetric"] {
    background: #ffffff; padding: 13px 15px; border-radius: 8px;
    border: 0.5px solid #e3e3dd;
}
.stMetric label, [data-testid="stMetric"] label {
    color: #8a8a82 !important; font-weight: 600; font-size: 11px;
    letter-spacing: .06em; text-transform: uppercase;
}
.stMetric [data-testid="stMetricValue"],
[data-testid="stMetric"] [data-testid="stMetricValue"] {
    color: #245d62 !important; font-weight: 600; font-size: 1.7rem;
}

/* Section header — uppercase label over gold hairline */
.section-header {
    font-weight: 600;
    font-size: 11px;
    color: #245d62;
    text-transform: uppercase;
    letter-spacing: 0.08em;
    margin: 1.5rem 0 0.8rem 0;
    padding-bottom: 6px;
    border-bottom: 1px solid #edc872;
    display: inline-block;
}

/* Links — teal, not coral (coral is reserved for alerts) */
a { color: #245d62; text-decoration: none; }
a:hover { color: #1a474b; text-decoration: underline; }

/* Download buttons */
.stDownloadButton button {
    width: 100%; background: #245d62; color: #fff !important; border: none;
}
.stDownloadButton button:hover { background: #1a474b; }
.stDownloadButton button p,
.stDownloadButton button span,
.stDownloadButton button:hover p,
.stDownloadButton button:hover span { color: #fff !important; }

/* Sidebar tags */
[data-testid="stSidebar"] .stMultiSelect [data-baseweb="tag"] {
    background: #245d62 !important; color: #fff !important;
}
[data-testid="stSidebar"] .stMultiSelect [data-baseweb="tag"] span { color: #fff !important; }
[data-testid="stSidebar"] .stMultiSelect [data-baseweb="tag"] svg  { fill: #fff !important; }

/* Expander — lighter frame (gold frame retired) */
[data-testid="stExpander"] { border: 0.5px solid #ececec; border-radius: 8px; }
details {
    border: 0.5px solid #ececec !important;
    border-radius: 8px !important;
}

/* Tab styling */
button[data-baseweb="tab"] {
    font-weight: 600;
    font-size: 0.9rem;
}
</style>
""", unsafe_allow_html=True)

DISCLAIMER = (
    "**About this data.** Figures come from OBMS as districts and charters "
    "reported them. They can contain reporting errors, and reports marked "
    "Submitted are still under review and can change. This is a working tool "
    "built by Lorenzo Dominguez, not an official NMPED publication. Check "
    "OBMS before relying on a number. See something off? "
    "[lorenzo.dominguez@ped.nm.gov](mailto:lorenzo.dominguez@ped.nm.gov)"
)

# ── Plotly Theme (NMPED brand – light mode) ─────────────────────────────────
_PLOTLY_BASE = dict(
    font=dict(family="sans-serif", color="#1a1a1a"),
    paper_bgcolor="rgba(0,0,0,0)",
    plot_bgcolor="rgba(0,0,0,0)",
    colorway=["#245d62", "#c64c43", "#edc872", "#f4784e", "#1a474b",
               "#5a9ea3", "#8fae5f", "#d4956a", "#b85a3a", "#7a8c6e"],
    hoverlabel=dict(
        bgcolor="#ffffff",
        bordercolor="#245d62",
        font=dict(family="sans-serif", color="#1a1a1a", size=13)
    ),
)

# Kept as a spreadable dict for simple cases (no xaxis/yaxis/margin overrides)
PLOTLY_LAYOUT = {
    **_PLOTLY_BASE,
    "xaxis": dict(gridcolor="#e5e7eb", zerolinecolor="#d1d5db"),
    "yaxis": dict(gridcolor="#e5e7eb", zerolinecolor="#d1d5db"),
    "margin": dict(l=40, r=20, t=50, b=40),
}


def plotly_layout(**overrides):
    """Return layout dict with defaults. Overrides replace conflicting keys."""
    base = dict(PLOTLY_LAYOUT)
    base.update(overrides)
    return base


# ── Fund Classification ─────────────────────────────────────────────────────
FUND_CLASSIFICATION = {
    "11": "Non-Reimbursable", "13": "Non-Reimbursable", "14": "Non-Reimbursable",
    "21": "Non-Reimbursable", "23": "Non-Reimbursable",
    "31": "Non-Reimbursable", "32": "Non-Reimbursable",
    "41": "Non-Reimbursable", "42": "Non-Reimbursable", "43": "Non-Reimbursable",
    "24": "Reimbursable", "25": "Reimbursable", "26": "Reimbursable",
    "27": "Reimbursable", "28": "Reimbursable", "29": "Reimbursable",
}


def classify_fund(fund_str):
    code = extract_code(str(fund_str))
    for prefix, classification in FUND_CLASSIFICATION.items():
        if code.startswith(prefix):
            return classification
    # Prefixes not in FUND_CLASSIFICATION used to be silently dropped from
    # the deficit lists. Name them so they stay visible.
    return "Unclassified"


# ── Google Drive File Registry ───────────────────────────────────────────────
# The registry now lives in gdrive_manifest.json next to this file, so adding
# a new fiscal year is a JSON edit (or a line in obms_extract.py that rewrites
# the manifest) rather than an app-code change. The embedded dict below is the
# fallback if the manifest is missing or unreadable.
_MANIFEST_PATH = Path(__file__).parent / "gdrive_manifest.json"

_EMBEDDED_GDRIVE_FILES = {
    "actuals_0607": "1mBFGIqZtNbmjms9tixqi8DfgPfetAvMO",
    "actuals_0708": "1vJJVSMbD1ju0OxvRTzmoAbQvjOasagp0",
    "actuals_0809": "1_SwqPE0QDvGypcNSYktD1rkEFNKHmFqA",
    "actuals_0910": "1xnY0wou-bsqFnlAU6RWl3FOfaKk9MM_5",
    "actuals_1011": "1tQKYqvRI6ej_3RhSVZVIPmOF9GPibk5T",
    "actuals_1112": "1fzTBqXM2W3gIsx04toM1a3t-MT9Bexdv",
    "actuals_1213": "1bL1so3JdDwtuhZ1Cvi5e4d8ziAMlN2Gm",
    "actuals_1314": "1BF1mw2f9BCrYy8Fcu1x6zdEvg3RBl4o-",
    "actuals_1415": "1Pon_SJpGwiOLBVp-e1OrT4HXetWiLD5Z",
    "actuals_1516": "16qOWF5qXtWIyKzsGVJiQpXbMoOYNYoGE",
    "actuals_1617": "1N457pcr8A-iLPVqd8-lyjSaAMFYcDQ53",
    "actuals_1718": "1iv6qP_dDGLUll0HPyaeSiNA0tfpV-Nah",
    "actuals_1819": "1Yc2fQB5Ijx-Ga3oaSXHhJFXKydmfYru1",
    "actuals_1920": "1lDIICfY_9UVxw47xdA82Op0Ah35HWMXJ",
    "actuals_2021": "1U1ORUp2XJXt1DMu7gbfabuh22kPUwGXW",
    "actuals_2122": "1PJbkgHOBsSw4Tx-T9kZsorgjrYqxo9zF",
    "actuals_2223": "1nbPZeYWElUaonhcaxGHkJUHefQVVaqVO",
    "actuals_2324": "1jVfoi5-4xPjV6hqWTJ2L3Pa5bHU9Z_Lj",
    "actuals_2425": "1WsRx1VQavPsUVn03KpzJS1ZC3knYIVE3",
    "actuals_2526": "1wOL0_N8CHw41ZU39NKVw2d0gSCnFnNZp",
    "actuals_2627": "1LoPkSgrZMli8tBAgfx3fPRQguyxSKhp3",
    "budget_0607": "1LRTFLetGC0ZKiSlkI5oFsGvuPLqkegBx",
    "budget_0708": "1aCbK3ypCRWR0azY9qTuNOrVVD56ZXXBe",
    "budget_0809": "1wsK1DjNjU1POztfEX2On2OuAzbnzJNhw",
    "budget_0910": "1wrO1geZ2Is60QMmeVrWNz90PiU2YJ-D5",
    "budget_1011": "1Jfs0rPvj6EuF8krvBDfwJv64QJYlfN7k",
    "budget_1112": "15slcUDekCisfFzpr9Xw5_E7vZy6UdmlP",
    "budget_1213": "1e66zGTPZyuRgW91R0YT_6_RF-_Rn38ge",
    "budget_1314": "1aahPbFPfTQJV3_fLBrcD76qeU4EA_7df",
    "budget_1415": "1BojztrPJxZBsp0AKzBLY9RBIJ7AqCYPN",
    "budget_1516": "1oZVSNIU_2OIm_h9yKoUYrJcahcZpnmkE",
    "budget_1617": "1AYeaAf8qsmHbGiNm-Cpgxa-K1qfjHnv4",
    "budget_1718": "1rDdY4IFl7rhVvUMDqYufYXklh2mYLc9j",
    "budget_1819": "1Hr2DRm_07s0tcD1iNAfH-8rgqB_q_N3w",
    "budget_1920": "1VhvNoSYOHDUnjwWWPc_OQn-SNMJs9s7E",
    "budget_2021": "15AbnyImhrU1vYAAekLLAz-yMxJ-HGhy4",
    "budget_2122": "12916Vd9nwNuXdC2zclOrGma-rR_LUWuJ",
    "budget_2223": "1Bw0D-tipP9GgaJuUE3RtPQ29eliaGBKF",
    "budget_2324": "18E3SoylOIM60XqmTOU_W8OQwV1KZdV77",
    "budget_2425": "1syvu_aOkCGGAaBRVTZK0yXbj8HUz8kb-",
    "budget_2526": "1aWUyeadbUT-HZYxthtZAlpLmmBOeRwE1",
    "budget_2627": "1VIIkyQMDq4lRFGhEn0EsCzo5YUSmkBNz"
}


def _load_gdrive_registry() -> dict:
    """Prefer gdrive_manifest.json; fall back to the embedded dict."""
    try:
        if _MANIFEST_PATH.exists():
            with open(_MANIFEST_PATH) as f:
                data = json.load(f)
            if isinstance(data, dict) and data:
                return data
    except Exception:
        pass  # unreadable manifest → embedded fallback
    return _EMBEDDED_GDRIVE_FILES


GDRIVE_FILES = _load_gdrive_registry()


def gdrive_download_url(file_id: str) -> str:
    return f"https://drive.google.com/uc?export=download&id={file_id}"


# ── Fiscal Year Helpers ──────────────────────────────────────────────────────
ALL_FY_CODES = sorted(set(k.split("_")[1] for k in GDRIVE_FILES.keys()))

def fy_key_to_code(fy_key: int) -> str:
    return f"{(fy_key-1) % 100:02d}{fy_key % 100:02d}"

def fy_code_to_key(fy_code: str) -> int:
    return 2000 + int(fy_code[2:4])

ALL_FY_KEYS = sorted([fy_code_to_key(c) for c in ALL_FY_CODES])
FY_LABELS = {k: f"{k-1}–{k}" for k in ALL_FY_KEYS}


# ── Column Contracts (used for pruned parquet reads + dtype prep) ────────────
# Full OBMS string: Fund, Function, Object, Program, Location, Job Class.
# This is the report GRAIN and the budget↔actuals join key. Adding a column
# here changes the row count of every export — attributes go in EXTRA_DIMS.
OBMS_DIMS = ["Budget Entity", "Fund", "Function", "Object", "Program", "Location", "Job Class"]

# ── Attribute dimensions (beyond the OBMS string) ────────────────────────────
# Columns the parquet carries that describe a row without being part of its
# account string. To surface a new one that already exists in the parquet,
# add ONE entry here — the loader, filters, and Report Builder all read this.
#   sides       fact tables that carry the column natively: "act", "bud"
#   derive_via  if the attribute is a property of an OBMS dimension (Location
#               Type is a property of Location), name it; the loader builds a
#               lookup from the side that has the column and maps it onto the
#               side that doesn't, so a filter applies to BOTH budget and
#               actuals. None = actuals-only attribute; filtering it leaves
#               the budget side untouched (the filter widget says so).
#   filter      show in the per-tab Dimension Filters expander
#   report      offer as a row dimension in the Report Builder
# If the column is NOT in the parquet yet, obms_extract.py has to emit it
# first; the entry here is still the only app-side change.
EXTRA_DIMS = {
    "Location Type": {"sides": ["act"], "derive_via": "Location", "filter": True, "report": True},
    # Status is one value per entity per quarter (submission workflow state),
    # so it's a GLOBAL sidebar control, not a per-tab filter — see the
    # "Actuals status" radio in main(). Still available as a report row dim.
    "Status":        {"sides": ["act"], "derive_via": None,       "filter": False, "report": True},
}

# Filterable dimensions (excludes entity which is global)
FILTER_DIMS = ["Fund", "Function", "Object", "Program", "Location", "Job Class"] + [
    d for d, spec in EXTRA_DIMS.items() if spec["filter"]
]

# New measure already in the parquet? Add it to the list below for its side
# AND to MEASURE_SPECS (Report Builder) — two lines.
ACTUALS_COLS = OBMS_DIMS + [
    "Account Type", "Reporting Period",
    "Actuals Period Amount", "Actuals YTDAmount", "Actuals Encumbrance", "Actuals FTE",
] + [d for d, spec in EXTRA_DIMS.items() if "act" in spec["sides"]]
BUDGET_COLS = OBMS_DIMS + [
    "Account Type",
    "Final Amt", "Final FTE", "Adjustment Amt", "Adjustment FTE",
    "Adjusted Amt", "Adjusted FTE",
] + [d for d, spec in EXTRA_DIMS.items() if "bud" in spec["sides"]]
# Repeated-string columns → Categoricals after concat (memory + groupby speed)
CATEGORICAL_COLS = OBMS_DIMS + ["Account Type", "Reporting Period"] + list(EXTRA_DIMS)


def enrich_derived_dims(act: pd.DataFrame, bud: pd.DataFrame) -> None:
    """
    For each EXTRA_DIMS entry with derive_via, copy the attribute onto the
    side that lacks it by looking it up on the parent dimension. Runs on
    plain string columns BEFORE the categorical cast (mapping through a
    categorical would silently produce NaN for unseen categories).
    Mutates in place; both frames are freshly concatenated at this point.
    """
    for dim, spec in EXTRA_DIMS.items():
        parent = spec.get("derive_via")
        if not parent:
            continue
        frames = (act, bud)
        have = [f for f in frames if len(f) > 0 and dim in f.columns and parent in f.columns]
        need = [f for f in frames if len(f) > 0 and dim not in f.columns and parent in f.columns]
        if not have or not need:
            continue
        # One value per parent key; if the source ever disagrees with itself,
        # the first non-null wins (drop_duplicates keeps first).
        lookup = (
            pd.concat([f[[parent, dim]] for f in have], ignore_index=True)
            .dropna(subset=[dim])
            .drop_duplicates(subset=[parent])
            .set_index(parent)[dim]
        )
        for f in need:
            f[dim] = f[parent].map(lookup)


def _download_pruned_parquet(file_key: str, file_id: str) -> pd.DataFrame:
    """
    Download one parquet from Google Drive and materialize only the columns
    the app uses. The whole file still travels over the wire (Drive doesn't
    support range requests on these links), but pruning at read time keeps
    peak memory to compressed-bytes + selected columns instead of the full
    decompressed table.

    UNCACHED on purpose: the trends summarizer calls this directly so a
    year's full frame lives only long enough to be aggregated, instead of
    being pinned in the cache. The single-FY path wraps this in cache_data
    below.
    """
    if not file_id:
        return pd.DataFrame()
    try:
        req = urllib.request.Request(
            gdrive_download_url(file_id),
            headers={"User-Agent": "Mozilla/5.0 (OBMS-Explorer)"},
        )
        with urllib.request.urlopen(req, timeout=180) as resp:
            buf = BytesIO(resp.read())

        import pyarrow.parquet as pq
        available = set(pq.ParquetFile(buf).schema_arrow.names)
        wanted = ACTUALS_COLS if file_key.startswith("actuals") else BUDGET_COLS
        cols = [c for c in wanted if c in available] or None

        buf.seek(0)
        return pd.read_parquet(buf, columns=cols)
    except Exception as e:
        st.warning(f"Failed to load {file_key}: {e}")
        return pd.DataFrame()


@st.cache_data(ttl=3600, show_spinner=False)
def load_single_parquet(file_key: str, file_id: str) -> pd.DataFrame:
    """Cached wrapper for the single-FY tabs. file_id is part of the cache
    key so a manifest update busts stale entries."""
    return _download_pruned_parquet(file_key, file_id)


@st.cache_resource(ttl=3600, show_spinner="Loading OBMS data…")
def get_year_data(fy_keys: tuple[int, ...]) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Concat all files for the selected fiscal years and prep dtypes, once.
    cache_resource hands back the SAME in-memory frames on every rerun
    (no per-rerun pickling/copying) — so these frames are READ-ONLY by
    contract. Downstream code must filter into new frames or .copy()
    before mutating, never assign into them.
    """
    actuals_dfs, budget_dfs = [], []
    fy_codes = [fy_key_to_code(k) for k in fy_keys]
    files_to_load = [f"{t}_{c}" for c in fy_codes for t in ["actuals", "budget"]
                     if f"{t}_{c}" in GDRIVE_FILES]
    if not files_to_load:
        return pd.DataFrame(), pd.DataFrame()

    progress = st.progress(0, text="Loading data...")
    for i, key in enumerate(files_to_load):
        progress.progress((i + 1) / len(files_to_load), text=f"Loading {key}.parquet...")
        df = load_single_parquet(key, GDRIVE_FILES.get(key, ""))
        if len(df) > 0:
            if key.startswith("actuals_"):
                actuals_dfs.append(df)
            else:
                budget_dfs.append(df)
    progress.empty()

    act = pd.concat(actuals_dfs, ignore_index=True) if actuals_dfs else pd.DataFrame()
    bud = pd.concat(budget_dfs, ignore_index=True) if budget_dfs else pd.DataFrame()

    # Map derived attributes (e.g. Location Type) onto the side that lacks
    # them so per-tab filters hit budget and actuals alike.
    enrich_derived_dims(act, bud)

    # Cast AFTER concat: concatenating categoricals with unequal category
    # sets silently falls back to object dtype, which defeats the purpose.
    for frame in (act, bud):
        for c in CATEGORICAL_COLS:
            if c in frame.columns:
                frame[c] = frame[c].astype("category")

    # Stamp when the data was actually pulled from Drive. cache_resource hands
    # back this same object until the TTL expires, so .attrs survives reruns;
    # the sidebar shows it instead of the render time (which said "now" even
    # when the frames were up to an hour old).
    act.attrs["loaded_at"] = datetime.now()

    return act, bud


# ── Helper Functions ─────────────────────────────────────────────────────────
def fmt_currency(val, compact=False):
    """$1,234 / -$1,234 (sign before the dollar sign, as OBMS shows it).
    Formatting the absolute value and prepending the sign avoids "$-1,234"."""
    if pd.isna(val):
        return "$0"
    sign, v = ("-" if val < 0 else ""), abs(val)
    if compact:
        if v >= 1_000_000_000:
            return f"{sign}${v/1_000_000_000:,.1f}B"
        if v >= 1_000_000:
            return f"{sign}${v/1_000_000:,.1f}M"
        if v >= 1_000:
            return f"{sign}${v/1_000:,.0f}K"
    return f"{sign}${v:,.0f}"


def fmt_acct_currency(val):
    """Format currency for accounting exports: $1,234.56 or ($1,234.56) for negatives."""
    if pd.isna(val):
        return ""
    if val < 0:
        return f"(${abs(val):,.2f})"
    return f"${val:,.2f}"


def fmt_pct(val):
    if pd.isna(val) or val == float('inf') or val == float('-inf'):
        return "N/A"
    return f"{val:.1f}%"


def extract_code(text):
    if pd.isna(text):
        return ""
    return str(text).split(" - ", 1)[0].strip()


def extract_name(text):
    if pd.isna(text):
        return ""
    parts = str(text).split(" - ", 1)
    return parts[1].strip() if len(parts) > 1 else parts[0].strip()


def fillna_numeric(df: pd.DataFrame, value=0) -> pd.DataFrame:
    """
    Fill NaNs in numeric columns only. A bare .fillna(0) after a merge
    raises on Categorical key columns (0 isn't a valid category), so all
    post-merge fills go through here.
    """
    num_cols = df.select_dtypes(include="number").columns
    df[num_cols] = df[num_cols].fillna(value)
    return df


@st.cache_data(show_spinner=False)
def to_excel_download(df: pd.DataFrame, sheet_name: str = "Data") -> bytes:
    """Cached: st.download_button eagerly evaluates its data argument, so
    without caching every rerun rebuilds every workbook on the page."""
    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        df.to_excel(writer, sheet_name=sheet_name, index=False)
    return output.getvalue()


def to_excel_multi(sheets: dict) -> bytes:
    """One workbook, one sheet per entry. Uncached — used for small frames
    (exceptions) where hashing a dict of DataFrames costs more than writing."""
    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        for name, df in sheets.items():
            df.to_excel(writer, sheet_name=str(name)[:31], index=False)
    return output.getvalue()


def get_unique_values(act_df, bud_df, col):
    """Get sorted unique values for a dimension across both datasets."""
    vals = set()
    if len(act_df) > 0 and col in act_df.columns:
        vals.update(act_df[col].dropna().unique())
    if len(bud_df) > 0 and col in bud_df.columns:
        vals.update(bud_df[col].dropna().unique())
    return sorted(vals)


def apply_dim_filters(df, filters: dict) -> pd.DataFrame:
    """Apply a dictionary of {column: [values]} filters to a DataFrame."""
    if len(df) == 0:
        return df
    for col, vals in filters.items():
        if vals and col in df.columns:
            df = df[df[col].isin(vals)]
    return df


# ══════════════════════════════════════════════════════════════════════════════
# BUDGET VS ACTUALS (shared by Budget Authority + Actuals tabs)
# ══════════════════════════════════════════════════════════════════════════════
def budget_vs_actuals(bud_df: pd.DataFrame, act_df: pd.DataFrame,
                      group_col: str) -> pd.DataFrame:
    """
    Aggregate budget authority against actuals + encumbrances by one
    dimension. Single source of truth for Available / % Used so the
    over-authority flag can't drift between tabs.
    """
    b_agg = bud_df.groupby(group_col, observed=True).agg(
        Adjusted_Budget=("Adjusted Amt", "sum"),
        Budget_FTE=("Adjusted FTE", "sum"),
    ).reset_index()

    a_agg = act_df.groupby(group_col, observed=True).agg(
        YTD_Actuals=("Actuals YTDAmount", "sum"),
        Encumbrance=("Actuals Encumbrance", "sum"),
        Actuals_FTE=("Actuals FTE", "sum"),
    ).reset_index()

    bva = fillna_numeric(b_agg.merge(a_agg, on=group_col, how="outer"))
    bva["Available"] = bva["Adjusted_Budget"] - bva["YTD_Actuals"] - bva["Encumbrance"]
    bva["Pct_Used"] = ((bva["YTD_Actuals"] + bva["Encumbrance"]) /
                       bva["Adjusted_Budget"].replace(0, np.nan) * 100)
    bva["Name"] = bva[group_col].apply(extract_name)
    return bva.sort_values("Adjusted_Budget", ascending=False)


# ══════════════════════════════════════════════════════════════════════════════
# EXCEPTIONS CORE (statewide compliance sweeps)
# ══════════════════════════════════════════════════════════════════════════════
# All three finders take unscoped (statewide) frames — the exceptions page
# deliberately ignores the sidebar entity. A half-cent tolerance keeps
# floating-point dust from flagging phantom exceptions.

def find_authority_exceptions(bud_df: pd.DataFrame, act_df: pd.DataFrame,
                              tol: float = 0.005) -> pd.DataFrame:
    """
    Entity × Function rows (expenditure side) where YTD + encumbrance
    exceeds adjusted budget authority — the NMAC function-level line.
    Spending against a function with zero loaded authority is flagged too
    (Adjusted Budget 0, % Used blank).
    """
    dims = ["Budget Entity", "Function"]
    b = bud_df[bud_df["Account Type"] == "E"] if len(bud_df) > 0 else bud_df
    a = act_df[act_df["Account Type"] == "E"] if len(act_df) > 0 else act_df

    def _g(df, colmap):
        if len(df) == 0 or any(d not in df.columns for d in dims):
            return pd.DataFrame(columns=dims + list(colmap))
        return df.groupby(dims, dropna=False, observed=True).agg(**colmap).reset_index()

    bg = _g(b, dict(Adjusted_Budget=("Adjusted Amt", "sum")))
    ag = _g(a, dict(YTD=("Actuals YTDAmount", "sum"),
                    Encumbrance=("Actuals Encumbrance", "sum")))
    m = bg.merge(ag, on=dims, how="outer")
    for c in ["Adjusted_Budget", "YTD", "Encumbrance"]:
        m[c] = pd.to_numeric(m[c], errors="coerce").fillna(0)

    m["Available"] = m["Adjusted_Budget"] - m["YTD"] - m["Encumbrance"]
    exc = m[m["Available"] < -tol].copy()
    exc["Over_By"] = -exc["Available"]
    exc["Pct_Used"] = ((exc["YTD"] + exc["Encumbrance"])
                       / exc["Adjusted_Budget"].replace(0, np.nan) * 100)
    return exc.sort_values("Over_By", ascending=False).reset_index(drop=True)


def find_cash_deficit_funds(act_df: pd.DataFrame,
                            tol: float = 0.005) -> pd.DataFrame:
    """
    Entity × Fund rows where expenditure YTD exceeds revenue YTD, across
    ALL funds, labeled by Fund_Class. Reimbursable funds are included but
    sorted last: spend-first-reimburse-later is their normal posture, so a
    deficit there is expected at points in the year, not a red flag.
    """
    dims = ["Budget Entity", "Fund"]
    cols = dims + ["Fund_Class", "Revenue_YTD", "Expenditure_YTD", "Net"]
    if len(act_df) == 0 or any(d not in act_df.columns for d in dims):
        return pd.DataFrame(columns=cols)

    rev = (act_df[act_df["Account Type"] == "R"]
           .groupby(dims, dropna=False, observed=True)
           .agg(Revenue_YTD=("Actuals YTDAmount", "sum")).reset_index())
    exp = (act_df[act_df["Account Type"] == "E"]
           .groupby(dims, dropna=False, observed=True)
           .agg(Expenditure_YTD=("Actuals YTDAmount", "sum")).reset_index())
    m = rev.merge(exp, on=dims, how="outer")
    for c in ["Revenue_YTD", "Expenditure_YTD"]:
        m[c] = pd.to_numeric(m[c], errors="coerce").fillna(0)

    m["Net"] = m["Revenue_YTD"] - m["Expenditure_YTD"]
    m["Fund_Class"] = m["Fund"].apply(classify_fund)
    exc = m[m["Net"] < -tol].copy()
    # Concern order first, then biggest deficit first within each class.
    exc["_rank"] = exc["Fund_Class"].map(
        {"Non-Reimbursable": 0, "Unclassified": 1, "Reimbursable": 2}).fillna(1)
    return (exc.sort_values(["_rank", "Net"], ascending=[True, True])[cols]
            .reset_index(drop=True))


def find_missing_actuals(bud_df: pd.DataFrame,
                         act_df: pd.DataFrame) -> pd.DataFrame:
    """
    Entities with a loaded budget but ZERO actuals rows for the selected
    period — the chase list. Expenditure budget included for context and
    triage order (biggest budgets first).
    """
    cols = ["Budget Entity", "Expenditure_Budget"]
    if len(bud_df) == 0 or "Budget Entity" not in bud_df.columns:
        return pd.DataFrame(columns=cols)

    all_ents = set(str(x) for x in bud_df["Budget Entity"].dropna().unique())
    reported = (set(str(x) for x in act_df["Budget Entity"].dropna().unique())
                if len(act_df) > 0 and "Budget Entity" in act_df.columns else set())
    missing = sorted(all_ents - reported)
    if not missing:
        return pd.DataFrame(columns=cols)

    e = (bud_df[bud_df["Account Type"] == "E"]
         .groupby("Budget Entity", dropna=False, observed=True)
         .agg(Expenditure_Budget=("Adjusted Amt", "sum")).reset_index())
    e["Budget Entity"] = e["Budget Entity"].astype(str)
    out = pd.DataFrame({"Budget Entity": missing}).merge(e, on="Budget Entity", how="left")
    out["Expenditure_Budget"] = pd.to_numeric(
        out["Expenditure_Budget"], errors="coerce").fillna(0)
    return out.sort_values("Expenditure_Budget", ascending=False).reset_index(drop=True)


# ── Actuals status + empty-actuals diagnostics ──────────────────────────────
STATUS_ALL = "All"


def _norm_status(s: pd.Series) -> pd.Series:
    """Trim + casefold so 'Submitted', 'submitted ' and 'SUBMITTED' compare
    equal. Goes through the 'string' dtype so NaN stays <NA> instead of
    becoming the literal text 'nan' (which a plain astype(str) would do)."""
    return s.astype("string").str.strip().str.casefold()


def status_options_from(act_df: pd.DataFrame) -> list[str]:
    """Distinct status labels for the radio, whitespace-trimmed. Nulls are
    not offered as a choice; they are only reachable through 'All'."""
    if len(act_df) == 0 or "Status" not in act_df.columns:
        return []
    vals = act_df["Status"].astype("string").str.strip().dropna().unique()
    # One radio choice per label regardless of case ('SUBMITTED' and
    # 'Submitted' filter identically, so offering both would be noise).
    by_key = {}
    for v in sorted(v for v in vals if v):
        by_key.setdefault(v.casefold(), v)
    return sorted(by_key.values())


def apply_status_filter(act_df: pd.DataFrame, choice: str) -> pd.DataFrame:
    """'All' returns the frame untouched: no mask is built, so null and
    unexpected status values can't be dropped. Any other choice matches on
    the normalized label."""
    if choice == STATUS_ALL or len(act_df) == 0 or "Status" not in act_df.columns:
        return act_df
    return act_df[(_norm_status(act_df["Status"]) == choice.strip().casefold()).fillna(False)]


# ── Quarterly vs. monthly reports ───────────────────────────────────────────
# Each OBMS report is a snapshot. Most entities file one per quarter (Q01-Q04);
# a few file monthly (M01-M12, fiscal month: M01 = July). Two kinds of column:
#   Activity (Period Amount)        → months ADD UP to the quarter
#   Snapshot (YTD, Encumbrance, FTE) → already as-of the report date, so only
#                                      the LATEST report in the quarter counts
# Same rule as the "Use Report" column in the Power BI model.
SNAPSHOT_COLS = ["Actuals YTDAmount", "Actuals Encumbrance", "Actuals FTE"]


def period_end_month(label) -> int | None:
    """Fiscal month a report runs through: Q01 → 3, M02 → 2. None for F
    periods (FY10-11 ARRA filings that sit outside the quarters)."""
    kind, num = str(label)[:1], str(label)[1:]
    if not num.isdigit() or kind not in ("Q", "M"):
        return None
    return int(num) * 3 if kind == "Q" else int(num)


def months_in_quarter(period: str) -> list[str]:
    """Q01 → ['M01', 'M02', 'M03']. Empty for anything that isn't a quarter."""
    if not str(period).startswith("Q"):
        return []
    end = period_end_month(period)
    return [f"M{m:02d}" for m in range(end - 2, end + 1)] if end else []


def order_periods(labels) -> list[str]:
    """Months and other labels first, quarters last, so the newest quarter
    is always the final item (the sidebar's default)."""
    return sorted((str(x) for x in labels), key=lambda x: (x.startswith("Q"), x))


def select_period(act_df: pd.DataFrame, period: str | None) -> pd.DataFrame:
    """
    Rows to use for a chosen period.

    A month (M02) returns exactly what was filed. A quarter (Q01) returns the
    quarterly reports PLUS, for entities that filed no quarterly report, that
    quarter's monthly ones. All of their months are kept so Period Amount adds
    up, but YTD / Encumbrance / FTE are zeroed on every month except the
    latest. That way every plain .sum() downstream is already right and no
    tab needs its own special case.
    """
    if not period or len(act_df) == 0:
        return act_df
    exact = act_df[act_df["Reporting Period"] == period]
    months = months_in_quarter(period)
    if not months:
        return exact
    monthly = act_df[act_df["Reporting Period"].isin(months)
                     & ~act_df["Budget Entity"].isin(exact["Budget Entity"].unique())]
    if len(monthly) == 0:
        return exact                      # all-quarterly year: nothing changes

    monthly = monthly.copy()              # act_df is shared and read-only
    entity = monthly["Budget Entity"].astype(str)
    label = monthly["Reporting Period"].astype(str)
    # transform("max") writes each entity's latest month onto all its rows.
    is_latest = label == label.groupby(entity).transform("max")
    cols = [c for c in SNAPSHOT_COLS if c in monthly.columns]
    monthly.loc[~is_latest, cols] = 0.0
    if "Status" in monthly.columns:
        # Status describes the report being used, so the earlier months follow
        # it. Otherwise "Approved" could keep M01 and drop M02's YTD.
        used = (monthly.loc[is_latest].assign(_e=entity[is_latest])
                .drop_duplicates("_e").set_index("_e")["Status"].astype(object))
        monthly["Status"] = pd.Series(entity.map(used), index=monthly.index).astype(
            act_df["Status"].dtype)
    return pd.concat([exact, monthly])


def monthly_reports_used(act_df: pd.DataFrame, period: str | None) -> dict[str, str]:
    """{entity: latest month used} for monthly reporters inside a quarter."""
    if len(act_df) == 0 or not months_in_quarter(period or ""):
        return {}
    m = act_df[act_df["Reporting Period"].isin(months_in_quarter(period))]
    return (m["Reporting Period"].astype(str)
            .groupby(m["Budget Entity"].astype(str)).max().to_dict())


def actuals_funnel(act_raw: pd.DataFrame, entity: str | None, period: str | None,
                   status: str, acct_type: str | None) -> list[tuple[str, int]]:
    """Row count after each scoping step, in the same order main() applies
    them. When the Report Builder comes back with no actuals, this shows
    which step emptied the frame."""
    steps = []
    a = act_raw
    steps.append(("Loaded for FY", len(a)))
    if entity and len(a) > 0:
        a = a[a["Budget Entity"] == entity]
        steps.append(("+ entity", len(a)))
    if period and len(a) > 0:
        a = select_period(a, period)
        steps.append((f"+ period {period}", len(a)))
    if status != STATUS_ALL:
        a = apply_status_filter(a, status)
        steps.append((f"+ status {status}", len(a)))
    if acct_type and len(a) > 0 and "Account Type" in a.columns:
        a = a[a["Account Type"] == acct_type]
        steps.append((f"+ account type {acct_type}", len(a)))
    return steps


# ══════════════════════════════════════════════════════════════════════════════
# REPORT BUILDER CORE
# ══════════════════════════════════════════════════════════════════════════════
REPORT_DIM_OPTIONS = ["Budget Entity"] + [
    d for d in FILTER_DIMS if d not in EXTRA_DIMS or EXTRA_DIMS[d]["report"]
]

# label: (side, source column, format kind)
MEASURE_SPECS = {
    "Beginning Budget":   ("bud", "Final Amt", "money"),
    "BAR Adjustments":    ("bud", "Adjustment Amt", "money"),
    "Adjusted Budget":    ("bud", "Adjusted Amt", "money"),
    "Beginning FTE":      ("bud", "Final FTE", "fte"),
    "Adjustment FTE":     ("bud", "Adjustment FTE", "fte"),
    "Adjusted FTE":       ("bud", "Adjusted FTE", "fte"),
    "Period Actuals":     ("act", "Actuals Period Amount", "money"),
    "YTD Actuals":        ("act", "Actuals YTDAmount", "money"),
    "Encumbrance":        ("act", "Actuals Encumbrance", "money"),
    "Actuals FTE":        ("act", "Actuals FTE", "fte"),
    "Available Balance":  ("derived", None, "money"),
    "Burn % (Act + Enc)": ("derived", None, "pct"),
}


def build_custom_report(act_df, bud_df, dims, measures, raw=False, totals=False):
    """
    Group both sides by `dims` (in order), outer-merge, and emit `measures`
    (in order). Derived measures (Available Balance, Burn %) pull their
    dependencies internally even when those aren't selected for display.
    Empty sides (e.g., no actuals submitted for the period) yield blank
    cells, same semantics as build_actuals_report.
    """
    dims = [d for d in dims if d in REPORT_DIM_OPTIONS]
    measures = [m for m in measures if m in MEASURE_SPECS]
    if not dims or not measures:
        return pd.DataFrame(columns=dims + measures)

    need_derived = any(MEASURE_SPECS[m][0] == "derived" for m in measures)
    bud_map = {m: MEASURE_SPECS[m][1] for m in measures if MEASURE_SPECS[m][0] == "bud"}
    act_map = {m: MEASURE_SPECS[m][1] for m in measures if MEASURE_SPECS[m][0] == "act"}
    if need_derived:
        bud_map.setdefault("Adjusted Budget", "Adjusted Amt")
        act_map.setdefault("YTD Actuals", "Actuals YTDAmount")
        act_map.setdefault("Encumbrance", "Actuals Encumbrance")

    def _agg(df, colmap):
        if not colmap:
            return None
        # Empty/column-less side → placeholder; to_numeric below fixes dtypes.
        if len(df) == 0 or any(d not in df.columns for d in dims) \
           or any(src not in df.columns for src in colmap.values()):
            return pd.DataFrame(columns=dims + list(colmap))
        return df.groupby(dims, dropna=False, observed=True).agg(
            **{out: (src, "sum") for out, src in colmap.items()}
        ).reset_index()

    b = _agg(bud_df, bud_map)
    a = _agg(act_df, act_map)

    if b is not None and a is not None:
        out = b.merge(a, on=dims, how="outer")
    else:
        out = (b if b is not None else a).copy()

    for col in list(bud_map) + list(act_map):
        out[col] = pd.to_numeric(out[col], errors="coerce")

    if need_derived:
        out["Available Balance"] = (
            out["Adjusted Budget"].fillna(0)
            - out["YTD Actuals"].fillna(0)
            - out["Encumbrance"].fillna(0)
        )
        denom = out["Adjusted Budget"].replace(0, np.nan)
        out["Burn % (Act + Enc)"] = (
            (out["YTD Actuals"].fillna(0) + out["Encumbrance"].fillna(0)) / denom * 100
        )

    out = out.sort_values(dims).reset_index(drop=True)

    # Totals computed from the internal numeric frame (Burn % recomputed
    # from summed components, never summed as a percentage).
    tot_row = None
    if totals and len(out) > 0:
        tot_row = {d: "" for d in dims}
        tot_row[dims[0]] = "TOTAL"
        for m in measures:
            if m == "Burn % (Act + Enc)":
                ab = out["Adjusted Budget"].sum(skipna=True)
                ye = out["YTD Actuals"].fillna(0).sum() + out["Encumbrance"].fillna(0).sum()
                tot_row[m] = (ye / ab * 100) if ab else np.nan
            else:
                tot_row[m] = out[m].sum(skipna=True)

    out = out[dims + measures]
    if tot_row is not None:
        out = pd.concat([out, pd.DataFrame([tot_row])], ignore_index=True)

    return out if raw else format_custom_report(out)


def format_custom_report(report: pd.DataFrame) -> pd.DataFrame:
    """Numeric custom report → formatted strings (for downloads)."""
    out = report.copy()
    for m in [c for c in out.columns if c in MEASURE_SPECS]:
        kind = MEASURE_SPECS[m][2]
        if kind == "money":
            out[m] = out[m].apply(lambda v: "" if pd.isna(v) else fmt_acct_currency(v))
        elif kind == "fte":
            out[m] = out[m].apply(lambda v: "" if pd.isna(v) else f"{float(v):.2f}")
        else:  # pct
            out[m] = out[m].apply(lambda v: "" if pd.isna(v) else f"{float(v):.2f}%")
    return out


# ── On-screen number formatting that keeps columns sortable ─────────────────
# A table cell can be TEXT that looks like a number ("$998,870.31") or a real
# NUMBER the browser merely displays with a format. Sorting text compares
# character by character, so "$999.99" lands above "$998,870.31" (the 4th
# character, 9, beats 8). column_config leaves the DataFrame numeric and
# tells Streamlit's grid how to draw each cell — sorting then uses the value.
def numeric_column_config(df: pd.DataFrame) -> dict:
    """Display format per numeric column, inferred from the column name:
    FTE → 2 decimals, % → 2 decimals with a percent sign, else dollars."""
    cfg = {}
    for col in df.columns:
        if not pd.api.types.is_numeric_dtype(df[col]):
            continue
        if "FTE" in col:
            cfg[col] = st.column_config.NumberColumn(format="%.2f")
        elif "%" in col:
            cfg[col] = st.column_config.NumberColumn(format="%.2f%%")
        else:
            cfg[col] = st.column_config.NumberColumn(format="dollar")
    return cfg


# ── Drill-down ───────────────────────────────────────────────────────────────
DRILL_DIMS = ["Budget Entity", "Fund", "Function", "Object"]
_BVA_BUD_COLS = ["Adjusted Amt", "Adjusted FTE"]
_BVA_ACT_COLS = ["Actuals YTDAmount", "Actuals Encumbrance", "Actuals FTE"]


def drill_breakdown(act_df: pd.DataFrame, bud_df: pd.DataFrame,
                    dim: str, value, by: str) -> pd.DataFrame:
    """Rows where `dim` == `value`, re-grouped by `by`, largest YTD first.
    Example: dim="Function", value="2100 - Support Services-Students",
    by="Budget Entity" answers "who reported the money in function 2100?"."""
    def _slice(df, measure_cols):
        # A side with no rows (or no columns at all, when nothing loaded)
        # becomes an empty frame that still has the columns groupby needs.
        if len(df) == 0 or dim not in df.columns or by not in df.columns:
            return pd.DataFrame(columns=[by] + measure_cols).astype(
                {c: "float64" for c in measure_cols})
        return df[df[dim] == value]

    bva = budget_vs_actuals(_slice(bud_df, _BVA_BUD_COLS),
                            _slice(act_df, _BVA_ACT_COLS), by)
    total = bva["YTD_Actuals"].sum()
    bva["Pct_of_YTD"] = bva["YTD_Actuals"] / total * 100 if total else np.nan
    return bva.sort_values("YTD_Actuals", ascending=False).reset_index(drop=True)


# ══════════════════════════════════════════════════════════════════════════════
# MULTI-YEAR TRENDS CORE
# ══════════════════════════════════════════════════════════════════════════════
# Strategy: never hold multiple years of line-level data in memory. Each
# fiscal year is downloaded once, aggregated to small summary frames, and
# the full frame is discarded. Historical years are immutable, so the
# summaries cache for 24h (and rebuild cheaply after that).

_ACT_SUMMARY_MEASURES = {
    "YTD": ("Actuals YTDAmount", "sum"),
    "Encumbrance": ("Actuals Encumbrance", "sum"),
    "Actuals_FTE": ("Actuals FTE", "sum"),
}
_BUD_SUMMARY_MEASURES = {
    "Adjusted_Budget": ("Adjusted Amt", "sum"),
    "Beginning_Budget": ("Final Amt", "sum"),
    "Adjusted_FTE": ("Adjusted FTE", "sum"),
}


@st.cache_data(ttl=86400, show_spinner=False)
def get_fy_summary(fy_key: int, actuals_id: str, budget_id: str) -> dict:
    """
    Download one fiscal year and reduce it to six small summary frames:
    actuals totals / by-fund / by-function (entity × account type × period)
    and budget totals / by-fund / by-function (entity × account type).
    Each frame carries an FY column. File ids in the cache key bust stale
    entries on manifest updates.
    """
    fy_code = fy_key_to_code(fy_key)
    act = _download_pruned_parquet(f"actuals_{fy_code}", actuals_id)
    bud = _download_pruned_parquet(f"budget_{fy_code}", budget_id)

    def _summarize(df, dims, measures):
        cols = ["FY"] + dims + list(measures)
        if len(df) == 0 or any(c not in df.columns for c in dims) \
           or any(src not in df.columns for src, _ in measures.values()):
            return pd.DataFrame(columns=cols)
        g = df.groupby(dims, dropna=False, observed=True).agg(
            **{out: spec for out, spec in measures.items()}
        ).reset_index()
        g.insert(0, "FY", fy_key)
        return g

    act_dims = ["Budget Entity", "Account Type", "Reporting Period"]
    bud_dims = ["Budget Entity", "Account Type"]
    return {
        "act_totals": _summarize(act, act_dims, _ACT_SUMMARY_MEASURES),
        "act_fund":   _summarize(act, act_dims + ["Fund"], _ACT_SUMMARY_MEASURES),
        "act_func":   _summarize(act, act_dims + ["Function"], _ACT_SUMMARY_MEASURES),
        "bud_totals": _summarize(bud, bud_dims, _BUD_SUMMARY_MEASURES),
        "bud_fund":   _summarize(bud, bud_dims + ["Fund"], _BUD_SUMMARY_MEASURES),
        "bud_func":   _summarize(bud, bud_dims + ["Function"], _BUD_SUMMARY_MEASURES),
    }


def load_trend_data(fy_keys: list[int]) -> dict:
    """Assemble per-year summaries into concatenated trend frames."""
    parts = {k: [] for k in ["act_totals", "act_fund", "act_func",
                             "bud_totals", "bud_fund", "bud_func"]}
    progress = st.progress(0, text="Building multi-year summaries…")
    for i, fy in enumerate(fy_keys):
        code = fy_key_to_code(fy)
        s = get_fy_summary(
            fy,
            GDRIVE_FILES.get(f"actuals_{code}", ""),
            GDRIVE_FILES.get(f"budget_{code}", ""),
        )
        for k, v in s.items():
            if len(v) > 0:
                parts[k].append(v)
        progress.progress((i + 1) / len(fy_keys),
                          text=f"Summarized {FY_LABELS.get(fy, fy)}")
    progress.empty()
    return {k: (pd.concat(v, ignore_index=True) if v else pd.DataFrame())
            for k, v in parts.items()}


def filter_trend_period(df: pd.DataFrame, period_mode: str) -> pd.DataFrame:
    """
    Keep one report per entity per FY: a fixed period (e.g. 'Q04') or each
    year's latest available ('Latest per year'). For a quarter, monthly
    reporters contribute their latest month in it. The summaries hold only
    snapshot measures (YTD, Encumbrance, FTE), so earlier months are dropped
    rather than zeroed.
    """
    if len(df) == 0 or "Reporting Period" not in df.columns:
        return df
    label = df["Reporting Period"].astype(str)
    end = pd.to_numeric(label.map(period_end_month), errors="coerce")

    if period_mode == "Latest per year":
        # Statewide, a year's latest quarter is the latest one with quarterly
        # filings. Otherwise five early M04s would stand in for the state.
        # A single entity just uses its own newest report.
        base = end if df["Budget Entity"].nunique() == 1 else end.where(label.str.startswith("Q"))
        newest = base.groupby(df["FY"]).transform("max")
        newest = newest.fillna(end.groupby(df["FY"]).transform("max"))
        q_end = np.ceil(newest / 3) * 3
    elif str(period_mode).startswith("Q"):
        q_end = pd.Series(float(period_end_month(period_mode)), index=df.index)
    else:
        return df[label == period_mode]

    in_q = df[(end > q_end - 3) & (end <= q_end)]
    # Rank by month; a quarterly report always wins.
    rank = end[in_q.index].where(~label[in_q.index].str.startswith("Q"), 99)
    best = rank.groupby([in_q["FY"], in_q["Budget Entity"].astype(str)]).transform("max")
    return in_q[rank == best]


def build_trend_totals(act_totals: pd.DataFrame, bud_totals: pd.DataFrame,
                       fy_keys: list[int]) -> pd.DataFrame:
    """
    Per-FY headline series. Inputs must already be entity-scoped and
    period-picked. Rows span all requested fiscal years so gaps (e.g. a
    budget-only year) show as missing points rather than vanishing.
    YoY is computed manually (pct_change's fill_method churn across pandas
    versions makes it a portability hazard).
    """
    rows = pd.DataFrame({"FY": sorted(fy_keys)})

    def series(df, acct, col):
        if len(df) == 0 or col not in df.columns:
            return pd.Series(dtype=float)
        return df[df["Account Type"] == acct].groupby("FY")[col].sum()

    rows["Revenue YTD"] = rows["FY"].map(series(act_totals, "R", "YTD"))
    rows["Expenditure YTD"] = rows["FY"].map(series(act_totals, "E", "YTD"))
    rows["Encumbrance"] = rows["FY"].map(series(act_totals, "E", "Encumbrance"))
    rows["Expenditure Budget"] = rows["FY"].map(series(bud_totals, "E", "Adjusted_Budget"))
    rows["Revenue Budget"] = rows["FY"].map(series(bud_totals, "R", "Adjusted_Budget"))
    rows["Budget FTE"] = rows["FY"].map(series(bud_totals, "E", "Adjusted_FTE"))
    rows["Actuals FTE"] = rows["FY"].map(series(act_totals, "E", "Actuals_FTE"))
    rows["% Spent"] = (rows["Expenditure YTD"]
                       / rows["Expenditure Budget"].replace(0, np.nan) * 100)
    prev = rows["Expenditure YTD"].shift(1)
    rows["Exp YoY %"] = (rows["Expenditure YTD"] / prev.replace(0, np.nan) - 1) * 100
    rows["FY Label"] = rows["FY"].map(FY_LABELS)
    return rows


# ══════════════════════════════════════════════════════════════════════════════
# BUDGET AUTHORITY REPORT BUILDER
# ══════════════════════════════════════════════════════════════════════════════
BUDGET_CSV_COLS = [
    "Entity", "Fund", "Function", "Object", "Program", "Location", "JobClass",
    "Beginning Budget", "Beginning FTE", "Adjustment Amount", "Adjustment FTE",
    "Adjusted Budget", "Adjusted FTE"
]


def build_budget_report(bud_df, entity_name, account_type, raw=False):
    """
    Build budget authority report:
    Entity, Fund, Function, Object, Program, Location, JobClass,
    Beginning Budget, Beginning FTE, Adjustment Amount, Adjustment FTE,
    Adjusted Budget, Adjusted FTE

    raw=False (default): accounting-formatted strings, matching the
    established export format. raw=True: unformatted numeric values for
    downstream pivoting/analysis.
    """
    b = bud_df[
        (bud_df["Budget Entity"] == entity_name) &
        (bud_df["Account Type"] == account_type)
    ].copy()

    if len(b) == 0:
        return pd.DataFrame(columns=BUDGET_CSV_COLS)

    agg = b.groupby(OBMS_DIMS, dropna=False, observed=True).agg(
        beg_budget=("Final Amt", "sum"),
        beg_fte=("Final FTE", "sum"),
        adj_amt=("Adjustment Amt", "sum"),
        adj_fte=("Adjustment FTE", "sum"),
        adj_budget=("Adjusted Amt", "sum"),
        adjusted_fte=("Adjusted FTE", "sum"),
    ).reset_index()

    agg = agg.sort_values(OBMS_DIMS).reset_index(drop=True)

    report = pd.DataFrame()
    report["Entity"] = agg["Budget Entity"]
    report["Fund"] = agg["Fund"]
    report["Function"] = agg["Function"]
    report["Object"] = agg["Object"]
    report["Program"] = agg["Program"]
    report["Location"] = agg["Location"]
    report["JobClass"] = agg["Job Class"]
    report["Beginning Budget"] = agg["beg_budget"]
    report["Beginning FTE"] = agg["beg_fte"]
    report["Adjustment Amount"] = agg["adj_amt"]
    report["Adjustment FTE"] = agg["adj_fte"]
    report["Adjusted Budget"] = agg["adj_budget"]
    report["Adjusted FTE"] = agg["adjusted_fte"]

    return report if raw else format_budget_report(report)


def format_budget_report(report: pd.DataFrame) -> pd.DataFrame:
    """Numeric budget report → accounting-formatted strings (for downloads).
    Works on a copy so the numeric frame stays usable for on-screen sorting."""
    report = report.copy()
    for col in ["Beginning Budget", "Adjustment Amount", "Adjusted Budget"]:
        report[col] = report[col].apply(fmt_acct_currency)
    for col in ["Beginning FTE", "Adjustment FTE", "Adjusted FTE"]:
        report[col] = report[col].apply(lambda v: "" if pd.isna(v) else f"{v:.2f}")
    return report


# ══════════════════════════════════════════════════════════════════════════════
# ACTUALS REPORT BUILDER (updated with Location)
# ══════════════════════════════════════════════════════════════════════════════
ACTUALS_CSV_COLS = [
    "Entity", "Fund", "Function", "Object", "Program", "Location", "JobClass",
    "Actuals Period Amount", "Actuals YTD", "Encumbrance", "Actuals FTE",
    "Adjusted Budget", "Adjusted FTE", "Available Balance", "Burn % (Actuals + Enc)"
]

_ACT_MONEY_COLS = ["Actuals Period Amount", "Actuals YTD", "Encumbrance"]
_ACT_SIDE_COLS = _ACT_MONEY_COLS + ["Actuals FTE"]
_BUD_SIDE_COLS = ["Adjusted Budget", "Adjusted FTE"]


def build_actuals_report(act_df, bud_df, entity_name, account_type, raw=False):
    """
    Build line-item actuals report with full OBMS string including Location.

    raw=False (default): accounting-formatted strings; budget-only rows show
    blank actuals cells and actuals-only rows show blank budget cells (as
    before). raw=True: unformatted numeric values with NaN in those cells
    (empty in CSV) for downstream pivoting/analysis.
    """
    act = act_df[
        (act_df["Budget Entity"] == entity_name) &
        (act_df["Account Type"] == account_type)
    ].copy() if len(act_df) > 0 else act_df.copy()

    bud = bud_df[
        (bud_df["Budget Entity"] == entity_name) &
        (bud_df["Account Type"] == account_type)
    ].copy() if len(bud_df) > 0 else bud_df.copy()

    if len(act) == 0 and len(bud) == 0:
        return pd.DataFrame(columns=ACTUALS_CSV_COLS)

    if len(act) > 0:
        a_agg = act.groupby(OBMS_DIMS, dropna=False, observed=True).agg(
            period_amt=("Actuals Period Amount", "sum"),
            ytd_amt=("Actuals YTDAmount", "sum"),
            enc_amt=("Actuals Encumbrance", "sum"),
            act_fte=("Actuals FTE", "sum"),
        ).reset_index()
    else:
        a_agg = pd.DataFrame(columns=OBMS_DIMS + ["period_amt", "ytd_amt", "enc_amt", "act_fte"])

    if len(bud) > 0:
        b_agg = bud.groupby(OBMS_DIMS, dropna=False, observed=True).agg(
            adj_budget=("Adjusted Amt", "sum"),
            adj_fte=("Adjusted FTE", "sum"),
        ).reset_index()
    else:
        b_agg = pd.DataFrame(columns=OBMS_DIMS + ["adj_budget", "adj_fte"])

    merged = b_agg.merge(a_agg, on=OBMS_DIMS, how="outer")

    # When one side has no rows at all — e.g., an entity whose budget is
    # loaded but which hasn't submitted actuals for the selected period —
    # its empty-frame placeholder above carries object-dtype columns, and
    # the merge propagates that. Force the measure columns numeric so the
    # arithmetic and the burn-% assignment below behave identically on the
    # empty-side path. (Root cause of the FY26-Q3 "Invalid value '[]' for
    # dtype 'float64'" crash for entities with no actuals yet.)
    for c in ["period_amt", "ytd_amt", "enc_amt", "act_fte", "adj_budget", "adj_fte"]:
        merged[c] = pd.to_numeric(merged[c], errors="coerce")

    merged["avail_balance"] = (
        merged["adj_budget"].fillna(0)
        - merged["ytd_amt"].fillna(0)
        - merged["enc_amt"].fillna(0)
    )

    has_budget = merged["adj_budget"].notna() & (merged["adj_budget"] != 0)
    has_actuals = merged["ytd_amt"].notna() | merged["enc_amt"].notna()
    merged["burn_pct"] = np.nan
    mask = has_actuals & has_budget
    if mask.any():  # assigning an empty selection into float64 raises on newer pandas
        merged.loc[mask, "burn_pct"] = (
            (merged.loc[mask, "ytd_amt"].fillna(0) + merged.loc[mask, "enc_amt"].fillna(0))
            / merged.loc[mask, "adj_budget"] * 100
        )

    merged = merged.sort_values(OBMS_DIMS).reset_index(drop=True)

    report = pd.DataFrame()
    report["Entity"] = merged["Budget Entity"]
    report["Fund"] = merged["Fund"]
    report["Function"] = merged["Function"]
    report["Object"] = merged["Object"]
    report["Program"] = merged["Program"]
    report["Location"] = merged["Location"]
    report["JobClass"] = merged["Job Class"]
    report["Actuals Period Amount"] = merged["period_amt"]
    report["Actuals YTD"] = merged["ytd_amt"]
    report["Encumbrance"] = merged["enc_amt"]
    report["Actuals FTE"] = merged["act_fte"]
    report["Adjusted Budget"] = merged["adj_budget"]
    report["Adjusted FTE"] = merged["adj_fte"]
    report["Available Balance"] = merged["avail_balance"]
    report["Burn % (Actuals + Enc)"] = merged["burn_pct"]

    # Blank out (NaN) actuals cols for budget-only rows, budget cols for
    # actuals-only rows — same semantics as before, applied to the numeric
    # frame so both raw and formatted paths agree.
    report.loc[~has_actuals, _ACT_SIDE_COLS] = np.nan
    report.loc[~has_budget, _BUD_SIDE_COLS] = np.nan

    return report if raw else format_actuals_report(report)


def format_actuals_report(report: pd.DataFrame) -> pd.DataFrame:
    """Numeric actuals report → accounting-formatted strings (for downloads)."""
    report = report.copy()
    for col in _ACT_MONEY_COLS + ["Adjusted Budget"]:
        report[col] = report[col].apply(
            lambda v: "" if pd.isna(v) else fmt_acct_currency(v)
        )
    for col in ["Actuals FTE", "Adjusted FTE"]:
        report[col] = report[col].apply(
            lambda v: "" if pd.isna(v) else f"{v:.2f}"
        )
    report["Available Balance"] = report["Available Balance"].apply(fmt_acct_currency)
    report["Burn % (Actuals + Enc)"] = report["Burn % (Actuals + Enc)"].apply(
        lambda v: "" if pd.isna(v) else f"{v:.2f}%"
    )

    return report


# ══════════════════════════════════════════════════════════════════════════════
# SALARY / BENEFITS CLASSIFICATION
# ══════════════════════════════════════════════════════════════════════════════
# Object codes 51xxx = Salaries, 52xxx = Benefits, 53xxx = Contracted Services
def classify_object_category(obj_str):
    code = extract_code(str(obj_str))
    if code.startswith("51"):
        return "Salaries"
    elif code.startswith("52"):
        return "Benefits"
    elif code.startswith("53"):
        return "Contracted Services"
    elif code.startswith("54"):
        return "Other Purchased Services"
    elif code.startswith("55"):
        return "Supplies"
    elif code.startswith("56"):
        return "Property"
    else:
        return "Other"


def classify_function_category(func_str):
    code = extract_code(str(func_str))
    if code.startswith("1"):
        return "Instruction"
    elif code.startswith("21"):
        return "Support - Students"
    elif code.startswith("22"):
        return "Support - Instruction"
    elif code.startswith("23"):
        return "General Administration"
    elif code.startswith("24"):
        return "School Administration"
    elif code.startswith("25"):
        return "Central Services"
    elif code.startswith("26"):
        return "Operations & Maintenance"
    elif code.startswith("27"):
        return "Student Transportation"
    elif code.startswith("3"):
        return "Food Services"
    elif code.startswith("4"):
        return "Capital Outlay"
    elif code.startswith("5"):
        return "Debt Service"
    else:
        return "Other"

# The ad-hoc report tab. One constant, so renaming it again is a one-line
# change — everything else (URL state, the tab's own code) refers to this.
TAB_PODHOC = "PODhoc"
TAB_NAMES = ["Overview", TAB_PODHOC, "Exceptions", "Budget Authority", "Actuals", "Trends", "Salary & Benefits"]
# Names a tab used to have → what it's called now, so old bookmarks keep working.
TAB_ALIASES = {"Report Builder": TAB_PODHOC}


# ── Sticky widgets ───────────────────────────────────────────────────────────
# Why this exists: Streamlit reruns the whole script on every click, and a
# widget's identity includes its options list. The entity/period/status
# lists differ by fiscal year, so switching FY used to look like a brand-new
# widget and reset to the default ("All Entities", latest period).
#
# The pattern: the user's PREFERENCE lives in its own session-state slot
# (_pref_<key>) that only the on_change callback writes — callbacks fire on
# user interaction, never when code sets a value. Each rerun we show the
# preference if this year's options contain it, else the default, without
# overwriting the preference. So a charter missing from FY18 comes back when
# you return to FY26.

def _remember_choice(key: str) -> None:
    """on_change callback: record what the user actually picked."""
    st.session_state[f"_pref_{key}"] = st.session_state[key]


def _resolve_sticky(key: str, options: list, default, label: str):
    """Pick the value to show for a sticky widget and seed it into
    session_state BEFORE the widget is created (Streamlit forbids writing
    a widget's key after it's instantiated in the same run)."""
    pref_key, warned_key = f"_pref_{key}", f"_warned_{key}"
    pref = st.session_state.get(pref_key)
    if pref is None:                 # never chosen → dynamic default
        shown = default
    elif pref in options:
        shown = pref
        st.session_state.pop(warned_key, None)
    else:
        shown = default
        # Toast once per missing preference, not on every rerun.
        if st.session_state.get(warned_key) != pref:
            st.toast(f"{label}: “{pref}” isn't in this fiscal year — showing "
                     f"“{default}”. Your choice comes back when it's available.")
            st.session_state[warned_key] = pref
    st.session_state[key] = shown
    return shown


def sticky_selectbox(label: str, options: list, key: str, default=None, **kwargs):
    if not options:
        return None
    default = options[0] if default is None else default
    _resolve_sticky(key, options, default, label)
    # No index= here: the value comes from session_state, and passing both
    # triggers Streamlit's "default value + Session State" warning.
    return st.selectbox(label, options=options, key=key,
                        on_change=_remember_choice, args=(key,), **kwargs)


def sticky_radio(label: str, options: list, key: str, default=None, **kwargs):
    if not options:
        return None
    default = options[0] if default is None else default
    _resolve_sticky(key, options, default, label)
    return st.radio(label, options=options, key=key,
                    on_change=_remember_choice, args=(key,), **kwargs)


# ── Report Builder state that must survive tab switches ─────────────────────
# Streamlit garbage-collects a widget's session_state entry at the end of any
# rerun in which that widget wasn't drawn. Visit Overview, and the Report
# Builder's dims/measures/filters were deleted — coming back reset them.
# Re-assigning a key to itself at the top of the run converts it from
# "widget state" to plain session state, which Streamlit never deletes.
RB_DEFAULT_DIMS = ["Fund", "Function", "Object"]
RB_DEFAULT_MEASURES = ["Adjusted Budget", "YTD Actuals", "Encumbrance",
                       "Available Balance", "Burn % (Act + Enc)"]
RB_STATE_KEYS = (["rb_dims", "rb_measures", "builder_acct_type", "rb_totals",
                  "rb_raw_vals", "exc_hide_reimb"]
                 + [f"builder_{d}" for d in FILTER_DIMS])


def keep_widget_state(keys) -> None:
    for k in keys:
        if k in st.session_state:
            st.session_state[k] = st.session_state[k]


def clean_multiselect_state(key: str, options: list) -> None:
    """Drop stored values the options list no longer has (a fund code from
    another fiscal year, a typo'd URL). A multiselect whose session value
    isn't in its options raises an error instead of rendering."""
    if key in st.session_state:
        allowed = set(options)
        st.session_state[key] = [v for v in st.session_state[key] if v in allowed]


# ── URL state (bookmarkable views) ───────────────────────────────────────────
# st.query_params is a dict-like view of the browser's ?query=string.
# Reading it gives what the URL said when the page loaded; assigning to it
# rewrites the address bar WITHOUT triggering a rerun.
#
# Flow: load_url_state() runs once per browser session and seeds the same
# session_state slots the widgets already use (the sticky _pref_ slots for
# the sidebar, the widget keys for the Report Builder). write_url_state()
# runs at the end of every rerun and mirrors current choices back out.
# Short param names keep links readable:
#   fy=2026  e=<entity>  p=Q04  s=Approved  tab=PODhoc
#   d=Fund,Function  m=YTD Actuals,Encumbrance  at=R  tot=1  raw=1
#   f_Fund=<value>&f_Fund=<value>   (repeat a key for a list)
QP_SIDEBAR = {"e": "sb_entity", "p": "sb_period", "s": "sb_status"}


def _fparam(dim: str) -> str:
    return "f_" + dim.replace(" ", "_")


def load_url_state() -> None:
    if st.session_state.get("_url_loaded"):
        return  # after the first run, widgets own the state, not the URL
    st.session_state["_url_loaded"] = True
    qp = st.query_params

    # Sidebar → the sticky preference slots, so an entity missing from the
    # linked FY falls back the same way a click would.
    if qp.get("fy", "").isdigit() and int(qp["fy"]) in ALL_FY_KEYS:
        st.session_state["_pref_sb_fy"] = int(qp["fy"])
    for param, key in QP_SIDEBAR.items():
        if qp.get(param):
            st.session_state[f"_pref_{key}"] = qp[param]
    tab = TAB_ALIASES.get(qp.get("tab"), qp.get("tab"))
    if tab in TAB_NAMES:
        st.session_state["active_tab"] = tab

    # Report Builder → its widget keys directly (validated against the
    # known option lists; anything unrecognized is ignored, not an error).
    if qp.get("d"):
        dims = [x for x in qp["d"].split(",") if x in REPORT_DIM_OPTIONS]
        if dims:
            st.session_state["rb_dims"] = list(dict.fromkeys(dims))
    if qp.get("m"):
        meas = [x for x in qp["m"].split(",") if x in MEASURE_SPECS]
        if meas:
            st.session_state["rb_measures"] = list(dict.fromkeys(meas))
    if qp.get("at") in ("E", "R"):
        st.session_state["builder_acct_type"] = qp["at"]
    if "tot" in qp:
        st.session_state["rb_totals"] = qp["tot"] == "1"
    if "raw" in qp:
        st.session_state["rb_raw_vals"] = qp["raw"] == "1"
    for dim in FILTER_DIMS:
        vals = qp.get_all(_fparam(dim))
        if vals:
            st.session_state[f"builder_{dim}"] = vals  # cleaned at render


def current_url_params() -> dict:
    """What the URL should say right now. Sidebar values are written only
    when you actually chose them (the _pref_ slots), so an untouched period
    stays 'latest' in a bookmark instead of freezing to today's quarter."""
    ss = st.session_state
    params = {}
    if ss.get("_pref_sb_fy") is not None:
        params["fy"] = str(ss["_pref_sb_fy"])
    for param, key in QP_SIDEBAR.items():
        v = ss.get(f"_pref_{key}")
        if v is not None and v not in ("— All Entities —", STATUS_ALL):
            params[param] = str(v)
    tab = ss.get("active_tab", TAB_NAMES[0])
    if tab != TAB_NAMES[0]:
        params["tab"] = tab
    if tab == TAB_PODHOC:
        params["d"] = ",".join(ss.get("rb_dims", RB_DEFAULT_DIMS))
        params["m"] = ",".join(ss.get("rb_measures", RB_DEFAULT_MEASURES))
        if ss.get("builder_acct_type", "E") != "E":
            params["at"] = ss["builder_acct_type"]
        if ss.get("rb_totals"):
            params["tot"] = "1"
        if ss.get("rb_raw_vals"):
            params["raw"] = "1"
        for dim in FILTER_DIMS:
            vals = ss.get(f"builder_{dim}") or []
            if vals:
                params[_fparam(dim)] = [str(v) for v in vals]
    return params


def write_url_state() -> None:
    params = current_url_params()
    # Compare first: rewriting identical params every rerun is wasted work.
    now = {k: (st.query_params.get_all(k) if isinstance(v, list) else st.query_params.get(k))
           for k, v in params.items()}
    if now != params or set(st.query_params.keys()) != set(params):
        st.query_params.from_dict(params)


def share_link() -> str:
    """Full URL for the current view. st.context.url is the app's own
    address as the browser sees it — on Hugging Face that's the direct
    *.hf.space URL (the app runs in an iframe inside the Space page)."""
    from urllib.parse import urlencode
    base = (st.context.url or "").split("?")[0]
    # safe="," keeps d=Fund,Function readable instead of d=Fund%2CFunction
    qs = urlencode(current_url_params(), doseq=True, safe=",")
    return f"{base}?{qs}" if qs else base


# ── Row-order controls (native ◀ ▶ instead of a drag-and-drop component) ──
def _move_dim(i: int, step: int) -> None:
    """on_click callback. Callbacks run BEFORE the rerun, so writing the
    multiselect's key here is legal — the widget picks it up when drawn."""
    dims = list(st.session_state.get("rb_dims", []))
    j = i + step
    if 0 <= j < len(dims):
        dims[i], dims[j] = dims[j], dims[i]
        st.session_state["rb_dims"] = dims


def render_dim_order(dims: list) -> None:
    """One compact '◀ 1. Fund ▶' chip per selected dimension. Index-based
    button keys are fine: the order list IS the state, and the callback
    swaps neighbours in it."""
    if len(dims) < 2:
        return
    st.caption("Row order — rows group left to right")
    # A horizontal container lays children out in a row, each sized to its
    # content (width="content"), wrapping to a new line when it runs out of
    # room — no fixed column math, so nothing gets clipped.
    with st.container(horizontal=True, vertical_alignment="center", gap="medium", wrap=True):
        for i, d in enumerate(dims):
            with st.container(horizontal=True, vertical_alignment="center",
                              gap="small", width="content", border=True):
                st.button("◀", key=f"rb_left_{i}", on_click=_move_dim, args=(i, -1),
                          disabled=i == 0, help=f"Move {d} earlier",
                          type="tertiary", width="content")
                st.markdown(f"**{i + 1}.** {d}", width="content")
                st.button("▶", key=f"rb_right_{i}", on_click=_move_dim, args=(i, 1),
                          disabled=i == len(dims) - 1, help=f"Move {d} later",
                          type="tertiary", width="content")


# ── Drill-down panel + hand-off to PODhoc ───────────────────────────────────
def _open_in_podhoc(dim: str, value, acct_type: str, statewide: bool,
                    src_tab: str | None = None) -> None:
    """on_click callback: configure PODhoc to list the lines behind one
    drill-down row, then switch tabs. Runs before the rerun, so writing
    widget keys (rb_dims, active_tab, ...) is allowed here."""
    ss = st.session_state
    # Start from the source tab's own dimension filters so the line list
    # matches the number that was clicked, then pin the clicked value.
    for d in FILTER_DIMS:
        ss[f"builder_{d}"] = list(ss.get(f"{src_tab}_{d}") or []) if src_tab else []
    if dim == "Budget Entity":
        # Entity is the global sidebar scope, not a per-tab filter — set the
        # sticky preference and the sidebar picks it up on the rerun.
        ss["_pref_sb_entity"] = value
        ss["rb_dims"] = ["Fund", "Function", "Object"]
    else:
        ss[f"builder_{dim}"] = [value]
        ss["rb_dims"] = (["Budget Entity"] if statewide else []) + ["Fund", "Function", "Object"]
    if "YTD Actuals" not in ss.get("rb_measures", []):
        ss["rb_measures"] = list(RB_DEFAULT_MEASURES)
    ss["builder_acct_type"] = acct_type
    ss["active_tab"] = TAB_PODHOC


def selected_row_value(event, df: pd.DataFrame, col: str):
    """Value of `col` in the row the user ticked in a selectable st.dataframe
    (None if nothing is ticked). Streamlit reports the row's POSITION in the
    DataFrame we passed in, regardless of how the user sorted the grid."""
    rows = event.selection.rows if event is not None else []
    if not rows or rows[0] >= len(df):
        return None
    return df.iloc[rows[0]][col]


def render_drill(act_df: pd.DataFrame, bud_df: pd.DataFrame, dim: str, value,
                 acct_type: str, key: str, statewide: bool,
                 src_tab: str | None = None) -> None:
    """Panel under a table: break one clicked row down by another dimension."""
    by_options = [d for d in DRILL_DIMS
                  if d != dim and (d != "Budget Entity" or statewide)]
    with st.container(border=True):
        st.markdown(f"**Drill-down** · {dim}: {value}")
        # dim is part of the key: a different clicked dimension gets a fresh
        # radio instead of inheriting a choice that isn't in its options.
        by = st.radio("Break down by", options=by_options, horizontal=True,
                      key=f"{key}_{dim}_by")
        t = drill_breakdown(act_df, bud_df, dim, value, by)
        if len(t) == 0:
            st.info("No rows behind this selection.")
            return
        disp = t[[by, "Adjusted_Budget", "YTD_Actuals", "Encumbrance",
                  "Available", "Pct_Used", "Pct_of_YTD"]].rename(columns={
            "Adjusted_Budget": "Adjusted Budget", "YTD_Actuals": "YTD Actuals",
            "Pct_Used": "% Used (Act+Enc)", "Pct_of_YTD": "% of this YTD"})
        st.dataframe(disp, column_config=numeric_column_config(disp),
                     width="stretch", hide_index=True,
                     height=min(400, len(disp) * 35 + 60))
        top = t.iloc[0]
        if len(t) > 1 and pd.notna(top["Pct_of_YTD"]) and top["Pct_of_YTD"] >= 50:
            st.caption(f"{top[by]} accounts for {top['Pct_of_YTD']:.1f}% of the "
                       f"YTD in this {dim.lower()}.")
        st.button("Open these lines in PODhoc →", key=f"{key}_{dim}_open",
                  on_click=_open_in_podhoc,
                  args=(dim, value, acct_type, statewide, src_tab),
                  help="Jumps to PODhoc with this selection applied, one row "
                       "per account line. Click the YTD Actuals header there "
                       "to sort largest first.")


def main():
    load_url_state()
    keep_widget_state(RB_STATE_KEYS)

    # ══════════════════════════════════════════════════════════════════════════════
    # SIDEBAR: Global Filters (Entity + FY + Period)
    # ══════════════════════════════════════════════════════════════════════════════
    with st.sidebar:
        # ── Logo ──────────────────────────────────────────────────────────────
        LOGO_PATH = Path(__file__).parent / "300 DPI NM PED Logo JPEG.jpg"
        LOGO_LINK = "https://web.ped.nm.gov/bureaus/school-budget-bureau/"

        def _load_logo():
            if not LOGO_PATH.exists():
                return None
            try:
                buf = BytesIO()
                Image.open(LOGO_PATH).save(buf, format="PNG")
                b64 = base64.b64encode(buf.getvalue()).decode()
                return (
                    f'<a href="{LOGO_LINK}" target="_blank">'
                    f'<img src="data:image/png;base64,{b64}" '
                    f'style="max-height:90px;height:auto;max-width:100%"></a>'
                )
            except Exception:
                return None

        logo = _load_logo()
        if logo:
            st.markdown(logo, unsafe_allow_html=True)
        st.caption("School Budget Bureau")
        st.markdown("---")

        fy_options = sorted(ALL_FY_KEYS, reverse=True)
        selected_fy = [sticky_selectbox(
            "Fiscal Year",
            options=fy_options,
            key="sb_fy",
            default=fy_options[0],
            format_func=lambda x: FY_LABELS.get(x, str(x))
        )]

    if not selected_fy:
        st.warning("Select at least one fiscal year.")
        st.stop()

    # Shared, cached, READ-ONLY frames — filter into new frames downstream,
    # .copy() before mutating. Never assign into these.
    act_raw, bud_raw = get_year_data(tuple(selected_fy))

    if len(act_raw) == 0 and len(bud_raw) == 0:
        st.error("No data loaded. Check that Google Drive files are publicly shared.")
        st.stop()

    with st.sidebar:
        # Period selector
        available_periods = order_periods(
            act_raw["Reporting Period"].dropna().unique()
        ) if len(act_raw) > 0 else []

        # Default = latest period in this FY; a period you picked sticks
        # across FY switches when that year has it.
        selected_period = sticky_selectbox(
            "Reporting Period",
            options=available_periods,
            key="sb_period",
            default=available_periods[-1] if available_periods else None,
            help="Q01-Q04 cover everyone: monthly reporters count through their "
                 "latest month in the quarter. Pick M01-M12 to see one month "
                 "exactly as filed."
        )

        # Actuals status (entity-level submission state for the quarter).
        # Default to everything so the pre-Status behaviour is preserved;
        # "Approved only" gives locked numbers for compliance work.
        status_options = status_options_from(act_raw)
        if status_options:
            selected_status = sticky_radio(
                "Actuals status",
                options=[STATUS_ALL] + status_options,
                key="sb_status",
                default=STATUS_ALL,
                horizontal=True,
                help="Status is set per entity per quarter. 'Approved' is locked; "
                     "'Submitted' is still under review and can change.",
            )
        else:
            selected_status = STATUS_ALL

        st.markdown("---")

        # Entity selector (global — applies to all tabs)
        all_entities = sorted(get_unique_values(act_raw, bud_raw, "Budget Entity"))
        selected_entity = sticky_selectbox(
            "Budget Entity",
            options=["— All Entities —"] + all_entities,
            key="sb_entity",
            default="— All Entities —",
            help="Select a specific district or charter school, or view all. "
                 "Your pick is kept when you change fiscal years."
        )

        st.markdown("---")
        act_count = len(act_raw)
        bud_count = len(bud_raw)
        st.caption(f"{act_count:,} actuals · {bud_count:,} budget rows · {len(selected_fy)} FY(s)")
        st.caption("Data source: OBMS")
        loaded_at = act_raw.attrs.get("loaded_at")
        if loaded_at:
            st.caption(f"Data pulled: {loaded_at.strftime('%d-%m-%Y %H:%M')} (server time; refreshes hourly)")


    # ── Apply global entity filter (boolean masks make new frames; the raw
    #    frames stay untouched, so no defensive full-frame copies needed) ────
    if selected_entity != "— All Entities —":
        act_global = act_raw[act_raw["Budget Entity"] == selected_entity] if len(act_raw) > 0 else act_raw
        bud_global = bud_raw[bud_raw["Budget Entity"] == selected_entity] if len(bud_raw) > 0 else bud_raw
    else:
        act_global = act_raw
        bud_global = bud_raw

    # Apply period filter to actuals
    # (a quarter also brings in monthly reporters: see select_period)
    act_global = select_period(act_global, selected_period)

    # Apply status filter to actuals (budget has no status — it's a snapshot).
    # "All" is a no-op inside apply_status_filter, so nulls/odd labels survive.
    act_global = apply_status_filter(act_global, selected_status)

    # Context labels
    fy_label = ", ".join(FY_LABELS.get(k, str(k)) for k in selected_fy)
    period_label = selected_period if selected_period else "All Periods"
    if selected_status != STATUS_ALL:
        period_label = f"{period_label} · {selected_status}"
    entity_label = selected_entity if selected_entity != "— All Entities —" else "All Entities"


    # ── Inline Tab Filter Helper ────────────────────────────────────────────────
    def render_tab_filters(tab_key: str, act_df: pd.DataFrame, bud_df: pd.DataFrame,
                        dims: list[str] = None, show_acct_type: bool = False):
        """
        Render inline dimensional filters for a tab.
        Returns (filtered_act, filtered_bud, account_type_selection).
        """
        if dims is None:
            dims = FILTER_DIMS

        filters = {}
        acct_type = None

        cols = st.columns(min(len(dims) + (1 if show_acct_type else 0), 4))
        col_idx = 0

        if show_acct_type:
            with cols[col_idx % len(cols)]:
                acct_type = st.radio(
                    "Account Type",
                    options=["E", "R"],
                    format_func=lambda x: "Expenditure" if x == "E" else "Revenue",
                    horizontal=True,
                    key=f"{tab_key}_acct_type"
                )
            col_idx += 1

        # If more dims than columns, use an expander
        if len(dims) <= 3:
            for dim in dims:
                with cols[col_idx % len(cols)]:
                    vals = get_unique_values(act_df, bud_df, dim)
                    clean_multiselect_state(f"{tab_key}_{dim}", vals)
                    selected = st.multiselect(dim, options=vals, key=f"{tab_key}_{dim}")
                    if selected:
                        filters[dim] = selected
                col_idx += 1
        else:
            with st.expander("Dimension Filters", expanded=False):
                fcols = st.columns(3)
                for i, dim in enumerate(dims):
                    with fcols[i % 3]:
                        vals = get_unique_values(act_df, bud_df, dim)
                        # An attribute only actuals carry can't narrow the
                        # budget side — say so on the widget rather than let
                        # a budget-vs-actuals view quietly mismatch.
                        act_only = (
                            len(bud_df) > 0 and dim not in bud_df.columns
                            and len(act_df) > 0 and dim in act_df.columns
                        )
                        label = f"{dim} (actuals only)" if act_only else dim
                        clean_multiselect_state(f"{tab_key}_{dim}", vals)
                        selected = st.multiselect(label, options=vals, key=f"{tab_key}_{dim}")
                        if selected:
                            filters[dim] = selected

        a = apply_dim_filters(act_df, filters)
        b = apply_dim_filters(bud_df, filters)

        if acct_type:
            if len(a) > 0 and "Account Type" in a.columns:
                a = a[a["Account Type"] == acct_type]
            if len(b) > 0 and "Account Type" in b.columns:
                b = b[b["Account Type"] == acct_type]

        return a, b, acct_type


    # ── Masthead ─────────────────────────────────────────────────────────────────
    st.markdown(f"""
    <div class="ped-eyebrow">New Mexico PED · School Budget Bureau</div>
    <div class="ped-title">OBMS Financial Explorer</div>
    <div class="ped-context">{entity_label} · {fy_label} · {period_label}</div>
    <div class="ped-rule"><span class="g"></span><span class="t"></span></div>
    """, unsafe_allow_html=True)

    # Flag unapproved figures up top, where people will actually see it.
    if len(act_global) > 0 and "Status" in act_global.columns:
        not_final = (_norm_status(act_global["Status"]) != "approved").fillna(True)
        n_prelim = act_global.loc[not_final, "Budget Entity"].nunique()
        n_all = act_global["Budget Entity"].nunique()
        if n_prelim:
            st.caption(f"**Preliminary:** {n_prelim} of {n_all} reports shown "
                       "are not yet approved and can change.")

    # Say which months stand in for the quarter, so a district that is behind
    # doesn't pass for a full quarter.
    months_used = monthly_reports_used(act_global, selected_period)
    if months_used:
        full = months_in_quarter(selected_period)[-1]
        behind = {e: m for e, m in months_used.items() if m != full}
        note = (f"{selected_period} includes {len(months_used)} monthly reporter(s): "
                + ", ".join(f"{e} ({m})" for e, m in sorted(months_used.items())) + ".")
        if behind:
            st.warning(note + f" Not yet through {full}: " + ", ".join(sorted(behind)) + ".")
        else:
            st.caption(note)


    # ── Tabs ─────────────────────────────────────────────────────────────────────

    # NOTE: state lives in the widget key alone. Passing both `index=` (from
    # session state) and `key="active_tab"` triggers Streamlit's "widget
    # created with a default value but also had its value set via Session
    # State" warning and can misbehave across versions.
    selected_tab = st.radio(
        "Navigation",
        options=TAB_NAMES,
        horizontal=True,
        label_visibility="collapsed",
        key="active_tab"
    )

    # ══════════════════════════════════════════════════════════════════════════════
    # TAB 1: OVERVIEW
    # ══════════════════════════════════════════════════════════════════════════════
    if st.session_state.active_tab == "Overview":

        # Revenue side totals
        rev_bud = bud_global[bud_global["Account Type"] == "R"] if len(bud_global) > 0 else pd.DataFrame()
        rev_act = act_global[act_global["Account Type"] == "R"] if len(act_global) > 0 else pd.DataFrame()
        exp_bud = bud_global[bud_global["Account Type"] == "E"] if len(bud_global) > 0 else pd.DataFrame()
        exp_act = act_global[act_global["Account Type"] == "E"] if len(act_global) > 0 else pd.DataFrame()

        rev_budget_total = rev_bud["Adjusted Amt"].sum() if len(rev_bud) > 0 else 0
        rev_ytd_total = rev_act["Actuals YTDAmount"].sum() if len(rev_act) > 0 else 0
        exp_budget_total = exp_bud["Adjusted Amt"].sum() if len(exp_bud) > 0 else 0
        exp_ytd_total = exp_act["Actuals YTDAmount"].sum() if len(exp_act) > 0 else 0
        exp_enc_total = exp_act["Actuals Encumbrance"].sum() if len(exp_act) > 0 else 0
        exp_balance = exp_budget_total - exp_ytd_total - exp_enc_total
        net_ytd = rev_ytd_total - exp_ytd_total

        # KPI Cards
        k1, k2, k3, k4, k5, k6 = st.columns(6)
        k1.metric("Revenue Budget", fmt_currency(rev_budget_total, compact=True))
        k2.metric("Revenue YTD", fmt_currency(rev_ytd_total, compact=True))
        k3.metric("Expenditure Budget", fmt_currency(exp_budget_total, compact=True))
        k4.metric("Expenditure YTD", fmt_currency(exp_ytd_total, compact=True))
        k5.metric("Encumbrance", fmt_currency(exp_enc_total, compact=True))
        k6.metric("Net (Rev − Exp YTD)", fmt_currency(net_ytd, compact=True))

        st.markdown("---")

        # ── Revenue vs Expenditure by Fund ───────────────────────────────────
        st.markdown('<div class="section-header">Revenue vs. Expenditure by Fund</div>', unsafe_allow_html=True)

        rev_by_fund = rev_act.groupby("Fund", observed=True).agg(
            Revenue_YTD=("Actuals YTDAmount", "sum")
        ).reset_index() if len(rev_act) > 0 else pd.DataFrame(columns=["Fund", "Revenue_YTD"])

        exp_by_fund = exp_act.groupby("Fund", observed=True).agg(
            Expenditure_YTD=("Actuals YTDAmount", "sum")
        ).reset_index() if len(exp_act) > 0 else pd.DataFrame(columns=["Fund", "Expenditure_YTD"])

        fund_merged = fillna_numeric(rev_by_fund.merge(exp_by_fund, on="Fund", how="outer"))
        fund_merged["Net"] = fund_merged["Revenue_YTD"] - fund_merged["Expenditure_YTD"]
        fund_merged["Total_Activity"] = fund_merged["Revenue_YTD"].abs() + fund_merged["Expenditure_YTD"].abs()
        fund_merged["Fund_Name"] = fund_merged["Fund"].apply(extract_name)
        fund_merged["Fund_Class"] = fund_merged["Fund"].apply(classify_fund)
        fund_merged = fund_merged.sort_values("Total_Activity", ascending=False)

        if len(fund_merged) > 0:
            top_chart = fund_merged.head(12)
            fig_revexp = go.Figure()
            fig_revexp.add_trace(go.Bar(
                name="Revenue YTD", x=top_chart["Fund_Name"], y=top_chart["Revenue_YTD"],
                marker_color="#245d62",
                hovertemplate="%{x}<br>Revenue: $%{y:,.0f}<extra></extra>"
            ))
            fig_revexp.add_trace(go.Bar(
                name="Expenditure YTD", x=top_chart["Fund_Name"], y=top_chart["Expenditure_YTD"],
                marker_color="#edc872",
                hovertemplate="%{x}<br>Expenditure: $%{y:,.0f}<extra></extra>"
            ))
            fig_revexp.update_layout(
                **plotly_layout(barmode="group", height=400,
                legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
                xaxis_tickangle=-30, yaxis_title="")
            )
            st.plotly_chart(fig_revexp, width="stretch")

        # ── Funds where expenditures exceed revenue ──────────────────────────
        deficit_funds = fund_merged[fund_merged["Net"] < 0].copy()
        deficit_funds["Deficit"] = deficit_funds["Net"].abs()

        if len(deficit_funds) > 0:
            st.markdown('<div class="section-header">Funds: Expenditures Exceed Revenue</div>', unsafe_allow_html=True)
            c1, c2 = st.columns(2)

            # Anything not known to be reimbursable is treated as a cash
            # concern — unclassified funds used to vanish from both tables.
            non_reimb = deficit_funds[deficit_funds["Fund_Class"] != "Reimbursable"]
            reimb = deficit_funds[deficit_funds["Fund_Class"] == "Reimbursable"]

            with c1:
                st.markdown("**Non-Reimbursable & Unclassified** _(cash concern)_")
                if len(non_reimb) > 0:
                    nr = non_reimb[["Fund", "Revenue_YTD", "Expenditure_YTD", "Net"]].copy()
                    nr.columns = ["Fund", "Revenue YTD", "Expenditure YTD", "Net"]
                    st.dataframe(nr.style.format({
                        "Revenue YTD": fmt_currency, "Expenditure YTD": fmt_currency, "Net": fmt_currency
                    }), width="stretch", height=min(300, len(non_reimb) * 40 + 60))
                else:
                    st.success("No non-reimbursable fund deficits.")

            with c2:
                st.markdown("**Reimbursable** _(expected: spend first, reimburse later)_")
                if len(reimb) > 0:
                    r = reimb[["Fund", "Revenue_YTD", "Expenditure_YTD", "Net"]].copy()
                    r.columns = ["Fund", "Revenue YTD", "Expenditure YTD", "Net"]
                    st.dataframe(r.style.format({
                        "Revenue YTD": fmt_currency, "Expenditure YTD": fmt_currency, "Net": fmt_currency
                    }), width="stretch", height=min(300, len(reimb) * 40 + 60))
                else:
                    st.info("No reimbursable fund deficits.")

        # ── By Budget Entity (statewide scope only) ──────────────────────────
        # The statewide totals above can't say WHO is behind a number. This
        # ranks entities by expenditure so an outlier sits on the top row.
        if selected_entity == "— All Entities —" and (len(exp_act) > 0 or len(rev_act) > 0):
            st.markdown('<div class="section-header">By Budget Entity</div>', unsafe_allow_html=True)

            def _by_entity(df, src, out):
                if len(df) == 0:
                    return pd.DataFrame(columns=["Budget Entity", out])
                return df.groupby("Budget Entity", observed=True).agg(
                    **{out: (src, "sum")}).reset_index()

            ent = _by_entity(exp_act, "Actuals YTDAmount", "Expenditure YTD")
            for df, src, out in [
                (exp_act, "Actuals Encumbrance", "Encumbrance"),
                (exp_bud, "Adjusted Amt", "Expenditure Budget"),
                (rev_act, "Actuals YTDAmount", "Revenue YTD"),
            ]:
                ent = ent.merge(_by_entity(df, src, out), on="Budget Entity", how="outer")
            ent = fillna_numeric(ent)
            ent["% Spent"] = (ent["Expenditure YTD"]
                              / ent["Expenditure Budget"].replace(0, np.nan) * 100)
            ent = ent[["Budget Entity", "Expenditure Budget", "Expenditure YTD",
                       "Encumbrance", "% Spent", "Revenue YTD"]].sort_values(
                "Expenditure YTD", ascending=False).reset_index(drop=True)

            ent_event = st.dataframe(
                ent, column_config=numeric_column_config(ent),
                width="stretch", height=min(320, len(ent) * 35 + 60), hide_index=True,
                on_select="rerun", selection_mode="single-row", key="ov_entity_tbl")
            st.caption("Sorted by Expenditure YTD, largest first — click any header "
                       "to re-sort. Tick a row to drill into that entity's expenditures.")
            ent_pick = selected_row_value(ent_event, ent, "Budget Entity")
            if ent_pick is not None:
                render_drill(exp_act, exp_bud, "Budget Entity", ent_pick, "E",
                             key="ov_entity_drill", statewide=True)

        # ── Budget Execution Gauges ──────────────────────────────────────────
        st.markdown('<div class="section-header">Budget Execution</div>', unsafe_allow_html=True)

        if selected_period and selected_period.startswith("Q"):
            quarter_num = int(selected_period[1:])
            expected_pct = quarter_num * 25
        elif selected_period and selected_period.startswith("M"):
            expected_pct = period_end_month(selected_period) / 12 * 100
        else:
            expected_pct = 50

        st.caption(
            f"Expected pace = quarter × 25% (Q04 → 100%). "
            f"**% Spent** = Expenditure YTD ÷ Adjusted Expenditure Budget, delta vs. expected pace. "
            f"**% Committed** = (Expenditure YTD + Encumbrance) ÷ Adjusted Expenditure Budget; red line at 100%. "
            f"**% Collected** = Revenue YTD ÷ Adjusted Revenue Budget, delta vs. expected pace. "
            f"Straight-line pace is a rough benchmark — revenue like property tax arrives in lumps."
        )

        exp_pct_spent = (exp_ytd_total / exp_budget_total * 100) if exp_budget_total else 0
        exp_pct_committed = ((exp_ytd_total + exp_enc_total) / exp_budget_total * 100) if exp_budget_total else 0
        rev_pct_collected = (rev_ytd_total / rev_budget_total * 100) if rev_budget_total else 0

        g1, g2, g3 = st.columns(3)

        with g1:
            fig_g = go.Figure(go.Indicator(
                mode="gauge+number+delta",
                value=exp_pct_spent,
                number={"suffix": "%", "font": {"size": 36}},
                delta={"reference": expected_pct, "suffix": "%", "relative": False},
                title={"text": "Exp. % Spent vs Expected", "font": {"size": 14}},
                gauge={
                    "axis": {"range": [0, 100], "ticksuffix": "%"},
                    "bar": {"color": "#245d62"}, "bgcolor": "#f4f3ef",
                    "steps": [{"range": [0, expected_pct], "color": "#ffffff"},
                            {"range": [expected_pct, 100], "color": "#e3e3dd"}],
                    "threshold": {"line": {"color": "#edc872", "width": 3},
                                "thickness": 0.8, "value": expected_pct}
                }
            ))
            fig_g.update_layout(**plotly_layout(height=250, margin=dict(l=30, r=30, t=60, b=20)))
            st.plotly_chart(fig_g, width="stretch")

        with g2:
            fig_g2 = go.Figure(go.Indicator(
                mode="gauge+number",
                value=exp_pct_committed,
                number={"suffix": "%", "font": {"size": 36}},
                title={"text": "Exp. % Committed (YTD + Enc)", "font": {"size": 14}},
                gauge={
                    "axis": {"range": [0, 120], "ticksuffix": "%"},
                    "bar": {"color": "#1a474b"}, "bgcolor": "#f4f3ef",
                    "steps": [{"range": [0, 100], "color": "#ffffff"},
                            {"range": [100, 120], "color": "#faece7"}],
                    "threshold": {"line": {"color": "#c64c43", "width": 3},
                                "thickness": 0.8, "value": 100}
                }
            ))
            fig_g2.update_layout(**plotly_layout(height=250, margin=dict(l=30, r=30, t=60, b=20)))
            st.plotly_chart(fig_g2, width="stretch")

        with g3:
            fig_g3 = go.Figure(go.Indicator(
                mode="gauge+number+delta",
                value=rev_pct_collected,
                number={"suffix": "%", "font": {"size": 36}},
                delta={"reference": expected_pct, "suffix": "%", "relative": False},
                title={"text": "Revenue % Collected vs Expected", "font": {"size": 14}},
                gauge={
                    "axis": {"range": [0, 120], "ticksuffix": "%"},
                    "bar": {"color": "#8fae5f"}, "bgcolor": "#f4f3ef",
                    "steps": [{"range": [0, expected_pct], "color": "#ffffff"},
                            {"range": [expected_pct, 120], "color": "#e3e3dd"}],
                    "threshold": {"line": {"color": "#edc872", "width": 3},
                                "thickness": 0.8, "value": expected_pct}
                }
            ))
            fig_g3.update_layout(**plotly_layout(height=250, margin=dict(l=30, r=30, t=60, b=20)))
            st.plotly_chart(fig_g3, width="stretch")

        # ── Expenditure by Function (treemap) ────────────────────────────────
        st.markdown('<div class="section-header">Expenditure by Function</div>', unsafe_allow_html=True)

        if len(exp_act) > 0:
            func_exp = exp_act.groupby("Function", observed=True).agg(
                YTD=("Actuals YTDAmount", "sum")
            ).reset_index()
            func_exp["Name"] = func_exp["Function"].apply(extract_name)
            func_exp = func_exp[func_exp["YTD"] > 0].sort_values("YTD", ascending=False)

            func_bud_agg = exp_bud.groupby("Function", observed=True).agg(
                Budget=("Adjusted Amt", "sum")
            ).reset_index() if len(exp_bud) > 0 else pd.DataFrame(columns=["Function", "Budget"])

            func_merged = fillna_numeric(func_exp.merge(func_bud_agg, on="Function", how="left"))
            func_merged["Pct_Spent"] = (func_merged["YTD"] / func_merged["Budget"].replace(0, np.nan) * 100)

            if len(func_merged) > 0:
                fig_tree = go.Figure(go.Treemap(
                    labels=func_merged["Name"].head(12),
                    values=func_merged["YTD"].head(12),
                    parents=[""] * min(12, len(func_merged)),
                    textinfo="label+value+percent root",
                    texttemplate="%{label}<br>$%{value:,.0f}<br>%{percentRoot:.1%}",
                    marker=dict(
                        colors=func_merged["Pct_Spent"].head(12).fillna(0),
                        colorscale=[[0, "#245d62"], [0.5, "#edc872"], [1, "#c64c43"]],
                        showscale=True,
                        colorbar=dict(title="% Spent", ticksuffix="%")
                    ),
                    hovertemplate="%{label}<br>YTD: $%{value:,.0f}<br>% Spent: %{color:.1f}%<extra></extra>"
                ))
                fig_tree.update_layout(**plotly_layout(height=420, margin=dict(l=10, r=10, t=30, b=10)))
                st.plotly_chart(fig_tree, width="stretch")


    # ══════════════════════════════════════════════════════════════════════════════
    # TAB 2: EXCEPTIONS
    # ══════════════════════════════════════════════════════════════════════════════
    elif st.session_state.active_tab == "Exceptions":

        is_statewide = selected_entity == "— All Entities —"
        st.markdown(
            f'<div class="section-header">{"Statewide " if is_statewide else ""}Exceptions</div>',
            unsafe_allow_html=True)
        st.caption(
            f"Scope: {entity_label} · {fy_label} · {period_label}. "
            + ("Pick an entity in the sidebar to see just its red flags. "
               if is_statewide else
               "Choose “— All Entities —” in the sidebar for the statewide sweep. ")
            + "Exports carry numeric values."
        )

        # Same scoped frames every other tab uses: entity + period + status
        # are applied once, upstream, in main(). (This tab used to rebuild
        # its own statewide slice from act_raw, which is why the entity and
        # status controls did nothing here.)
        exc_act, exc_bud = act_global, bud_global

        over = find_authority_exceptions(exc_bud, exc_act)
        cash = find_cash_deficit_funds(exc_act)
        missing = find_missing_actuals(exc_bud, exc_act)
        cash_concern = cash[cash["Fund_Class"] != "Reimbursable"] if len(cash) > 0 else cash

        em1, em2, em3, em4 = st.columns(4)
        em1.metric("Entities Over Authority",
                   f"{over['Budget Entity'].nunique():,}" if len(over) > 0 else "0")
        em2.metric("Over-Authority Lines", f"{len(over):,}")
        em3.metric("Cash-Deficit Funds", f"{len(cash_concern):,}",
                   help="Non-reimbursable and unclassified funds only. Reimbursable "
                        "deficits appear in the table below but aren't counted.")
        em4.metric("Missing Actuals", f"{len(missing):,}")

        # ── 1. Over budget authority (function level) ─────────────────────────
        st.markdown("---")
        st.markdown('<div class="section-header">Over Budget Authority — Function Level</div>',
                    unsafe_allow_html=True)
        st.caption(
            "NMAC requires budget authority at the function level. Includes "
            "spending against functions with no loaded authority (Adjusted "
            "Budget $0, % Used blank)."
        )
        if len(over) > 0:
            over_disp = over.rename(columns={
                "Budget Entity": "Entity", "Adjusted_Budget": "Adjusted Budget",
                "YTD": "YTD Actuals", "Over_By": "Over By", "Pct_Used": "% Used"})
            st.dataframe(
                over_disp.style.format({
                    "Adjusted Budget": fmt_currency, "YTD Actuals": fmt_currency,
                    "Encumbrance": fmt_currency, "Available": fmt_currency,
                    "Over By": fmt_currency, "% Used": "{:.1f}%",
                }, na_rep="—").map(
                    lambda v: "color: #c64c43; font-weight: 600"
                    if isinstance(v, (int, float)) and v < 0 else "",
                    subset=["Available"]
                ).map(
                    lambda v: "color: #c64c43; font-weight: 600"
                    if isinstance(v, (int, float)) and v > 0 else "",
                    subset=["Over By"]
                ),
                width="stretch", height=min(500, len(over_disp) * 35 + 60)
            )
            st.download_button(
                "Over-Authority CSV", data=over.to_csv(index=False),
                file_name=f"exceptions_over_authority_fy{fy_key_to_code(selected_fy[0])}.csv",
                mime="text/csv", key="exc_dl_over")
        else:
            st.success("No entity exceeds function-level budget authority for this period.")

        # ── 2. Cash deficits (all funds, labeled) ────────────────────────────
        st.markdown("---")
        st.markdown('<div class="section-header">Cash Deficits — Expenditures Exceed Revenue</div>',
                    unsafe_allow_html=True)
        st.caption(
            "Every fund where expenditures exceed revenue YTD, sorted by concern: "
            "Non-Reimbursable first, then Unclassified (fund prefix not in the "
            "classification map), then Reimbursable. A reimbursable deficit is "
            "usually expected — those funds spend first and draw down "
            "reimbursement later — so read it against where you are in the year."
        )
        hide_reimb = st.checkbox("Hide reimbursable funds", key="exc_hide_reimb")
        cash_view = cash_concern if hide_reimb else cash
        if len(cash_view) > 0:
            cash_disp = cash_view.rename(columns={
                "Budget Entity": "Entity", "Fund_Class": "Fund Class",
                "Revenue_YTD": "Revenue YTD", "Expenditure_YTD": "Expenditure YTD"})
            st.dataframe(
                cash_disp.style.format({
                    "Revenue YTD": fmt_currency, "Expenditure YTD": fmt_currency,
                    "Net": fmt_currency,
                }).map(
                    lambda v: "color: #c64c43; font-weight: 600"
                    if isinstance(v, (int, float)) and v < 0 else "",
                    subset=["Net"]
                ),
                width="stretch", height=min(500, len(cash_disp) * 35 + 60)
            )
            st.download_button(
                "Cash-Deficit CSV", data=cash_view.to_csv(index=False),
                file_name=f"exceptions_cash_deficit_fy{fy_key_to_code(selected_fy[0])}.csv",
                mime="text/csv", key="exc_dl_cash")
        else:
            st.success("No fund in scope is running a cash deficit for this period.")

        # ── 3. No actuals submitted ──────────────────────────────────────────
        st.markdown("---")
        st.markdown('<div class="section-header">No Actuals Submitted</div>',
                    unsafe_allow_html=True)
        st.caption(
            f"Entities with a loaded budget but no actuals rows for "
            f"{period_label} — the chase list, biggest budgets first."
            + (f" With status set to {selected_status}, this also lists entities "
               f"that submitted but aren't at that status yet."
               if selected_status != STATUS_ALL else "")
        )
        if len(missing) > 0:
            miss_disp = missing.rename(columns={
                "Budget Entity": "Entity", "Expenditure_Budget": "Expenditure Budget"})
            st.dataframe(
                miss_disp.style.format({"Expenditure Budget": fmt_currency}),
                width="stretch", height=min(500, len(miss_disp) * 35 + 60)
            )
            st.download_button(
                "Missing-Actuals CSV", data=missing.to_csv(index=False),
                file_name=f"exceptions_missing_actuals_fy{fy_key_to_code(selected_fy[0])}.csv",
                mime="text/csv", key="exc_dl_missing")
        else:
            st.success(f"Every entity with a loaded budget has submitted actuals for {period_label}.")

        # ── Combined workbook ────────────────────────────────────────────────
        st.markdown("---")
        period_code = selected_period.lower() if selected_period else "all"
        st.download_button(
            "All Exceptions (Excel, 3 sheets)",
            data=to_excel_multi({
                "Over Authority": over,
                "Cash Deficit Funds": cash,
                "Missing Actuals": missing,
            }),
            file_name=(f"exceptions_{'statewide' if is_statewide else selected_entity.replace(' ', '_')}"
                       f"_fy{fy_key_to_code(selected_fy[0])}_{period_code}.xlsx"),
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="exc_dl_all")


    # ══════════════════════════════════════════════════════════════════════════════
    # TAB 3: BUDGET AUTHORITY
    # ══════════════════════════════════════════════════════════════════════════════
    elif st.session_state.active_tab == "Budget Authority":

        st.markdown('<div class="section-header">Budget Authority Analysis</div>', unsafe_allow_html=True)

        bud_act_f, bud_bud_f, bud_acct_type = render_tab_filters(
            "budget", act_global, bud_global, dims=FILTER_DIMS, show_acct_type=True
        )
        bud_acct_label = "Expenditure" if bud_acct_type == "E" else "Revenue"

        # ── Summary KPIs ─────────────────────────────────────────────────────
        beg_total = bud_bud_f["Final Amt"].sum() if len(bud_bud_f) > 0 else 0
        adj_amt_total = bud_bud_f["Adjustment Amt"].sum() if len(bud_bud_f) > 0 else 0
        adj_bud_total = bud_bud_f["Adjusted Amt"].sum() if len(bud_bud_f) > 0 else 0
        beg_fte_total = bud_bud_f["Final FTE"].sum() if len(bud_bud_f) > 0 else 0
        adj_fte_total = bud_bud_f["Adjusted FTE"].sum() if len(bud_bud_f) > 0 else 0

        bk1, bk2, bk3, bk4, bk5 = st.columns(5)
        bk1.metric("Beginning Budget", fmt_currency(beg_total, compact=True))
        bk2.metric("BAR Adjustments", fmt_currency(adj_amt_total, compact=True))
        bk3.metric("Adjusted Budget", fmt_currency(adj_bud_total, compact=True))
        bk4.metric("Beginning FTE", f"{beg_fte_total:,.1f}")
        bk5.metric("Adjusted FTE", f"{adj_fte_total:,.1f}")

        st.markdown("---")

        # ── Revenue Budget vs Expenditure Budget ─────────────────────────────
        st.markdown("#### Revenue Budget vs. Expenditure Budget")
        st.caption(
            "Revenue and expenditure budgets must balance. This shows where approved "
            "budget authority is allocated across revenue sources and expenditure categories."
        )

        rev_bud_tab = bud_global[bud_global["Account Type"] == "R"] if len(bud_global) > 0 else pd.DataFrame()
        exp_bud_tab = bud_global[bud_global["Account Type"] == "E"] if len(bud_global) > 0 else pd.DataFrame()

        rb1, rb2 = st.columns(2)

        with rb1:
            st.markdown("**Revenue Budget by Fund**")
            if len(rev_bud_tab) > 0:
                rev_by_fund_bud = rev_bud_tab.groupby("Fund", observed=True).agg(
                    Beginning=("Final Amt", "sum"),
                    Adjustments=("Adjustment Amt", "sum"),
                    Adjusted=("Adjusted Amt", "sum"),
                ).reset_index().sort_values("Adjusted", ascending=False)
                rev_by_fund_bud["Fund_Name"] = rev_by_fund_bud["Fund"].apply(extract_name)

                fig_rev_bud = go.Figure()
                fig_rev_bud.add_trace(go.Bar(
                    name="Beginning", y=rev_by_fund_bud["Fund_Name"].head(10),
                    x=rev_by_fund_bud["Beginning"].head(10),
                    orientation="h", marker_color="#245d62",
                    hovertemplate="%{y}<br>Beginning: $%{x:,.0f}<extra></extra>"
                ))
                fig_rev_bud.add_trace(go.Bar(
                    name="BAR Adjustments", y=rev_by_fund_bud["Fund_Name"].head(10),
                    x=rev_by_fund_bud["Adjustments"].head(10),
                    orientation="h", marker_color="#c64c43",
                    hovertemplate="%{y}<br>Adjustments: $%{x:,.0f}<extra></extra>"
                ))
                fig_rev_bud.update_layout(
                    **plotly_layout(barmode="stack", height=400,
                    yaxis=dict(autorange="reversed", gridcolor="#e5e7eb"),
                    legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1)),
                )
                st.plotly_chart(fig_rev_bud, width="stretch")
            else:
                st.info("No revenue budget data.")

        with rb2:
            st.markdown("**Expenditure Budget by Function**")
            if len(exp_bud_tab) > 0:
                exp_by_func_bud = exp_bud_tab.groupby("Function", observed=True).agg(
                    Beginning=("Final Amt", "sum"),
                    Adjustments=("Adjustment Amt", "sum"),
                    Adjusted=("Adjusted Amt", "sum"),
                ).reset_index().sort_values("Adjusted", ascending=False)
                exp_by_func_bud["Func_Name"] = exp_by_func_bud["Function"].apply(extract_name)

                fig_exp_bud = go.Figure()
                fig_exp_bud.add_trace(go.Bar(
                    name="Beginning", y=exp_by_func_bud["Func_Name"].head(10),
                    x=exp_by_func_bud["Beginning"].head(10),
                    orientation="h", marker_color="#edc872",
                    hovertemplate="%{y}<br>Beginning: $%{x:,.0f}<extra></extra>"
                ))
                fig_exp_bud.add_trace(go.Bar(
                    name="BAR Adjustments", y=exp_by_func_bud["Func_Name"].head(10),
                    x=exp_by_func_bud["Adjustments"].head(10),
                    orientation="h", marker_color="#f4784e",
                    hovertemplate="%{y}<br>Adjustments: $%{x:,.0f}<extra></extra>"
                ))
                fig_exp_bud.update_layout(
                    **plotly_layout(barmode="stack", height=400,
                    yaxis=dict(autorange="reversed", gridcolor="#e5e7eb"),
                    legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1)),
                )
                st.plotly_chart(fig_exp_bud, width="stretch")
            else:
                st.info("No expenditure budget data.")

        # ── BAR Analysis: Where are adjustments happening? ───────────────────
        st.markdown("---")
        st.markdown("#### BAR Adjustment Analysis")
        st.caption("Identifies where budget adjustments (BARs) have shifted funding.")

        if len(bud_bud_f) > 0:
            # Only show lines with non-zero adjustments
            bars_data = bud_bud_f[bud_bud_f["Adjustment Amt"] != 0].copy()

            if len(bars_data) > 0:
                bar_by_fund = bars_data.groupby("Fund", observed=True).agg(
                    Increases=("Adjustment Amt", lambda x: x[x > 0].sum()),
                    Decreases=("Adjustment Amt", lambda x: x[x < 0].sum()),
                    Net_Adjustment=("Adjustment Amt", "sum"),
                ).reset_index()
                bar_by_fund["Fund_Name"] = bar_by_fund["Fund"].apply(extract_name)
                bar_by_fund = bar_by_fund.sort_values("Net_Adjustment", key=abs, ascending=False)

                # Waterfall-style chart
                fig_bar = go.Figure()
                fig_bar.add_trace(go.Bar(
                    name="Increases",
                    y=bar_by_fund["Fund_Name"].head(12),
                    x=bar_by_fund["Increases"].head(12),
                    orientation="h", marker_color="#c64c43",
                    hovertemplate="%{y}<br>Increases: $%{x:,.0f}<extra></extra>"
                ))
                fig_bar.add_trace(go.Bar(
                    name="Decreases",
                    y=bar_by_fund["Fund_Name"].head(12),
                    x=bar_by_fund["Decreases"].head(12),
                    orientation="h", marker_color="#f4784e",
                    hovertemplate="%{y}<br>Decreases: $%{x:,.0f}<extra></extra>"
                ))
                fig_bar.update_layout(
                    **plotly_layout(barmode="relative", height=max(300, min(12, len(bar_by_fund)) * 32),
                    yaxis=dict(autorange="reversed", gridcolor="#e5e7eb"),
                    legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
                    title=f"{bud_acct_label} BAR Adjustments by Fund")
                )
                st.plotly_chart(fig_bar, width="stretch")

                # Detail table
                bar_detail = bars_data.groupby(["Fund", "Function"], observed=True).agg(
                    Beginning=("Final Amt", "sum"),
                    Adjustment=("Adjustment Amt", "sum"),
                    Adjusted=("Adjusted Amt", "sum"),
                    FTE_Adj=("Adjustment FTE", "sum"),
                ).reset_index().sort_values("Adjustment", key=abs, ascending=False)

                st.dataframe(
                    bar_detail.style.format({
                        "Beginning": fmt_currency, "Adjustment": fmt_currency,
                        "Adjusted": fmt_currency, "FTE_Adj": "{:,.2f}"
                    }).map(
                        lambda v: "color: #245d62" if isinstance(v, (int, float)) and v > 0
                        else ("color: #c64c43" if isinstance(v, (int, float)) and v < 0 else ""),
                        subset=["Adjustment"]
                    ),
                    width="stretch", height=min(500, len(bar_detail) * 35 + 60)
                )
            else:
                st.info("No BAR adjustments found for current filters.")

        # ── Budget vs Actuals Comparison (exceeding budget authority) ─────────
        st.markdown("---")
        st.markdown("#### Budget Authority vs. Actuals")
        st.caption(
            "NMAC requires budget authority at the function level. This view checks "
            "for expenditures exceeding budget authority, with optional drill-down to object."
        )

        if len(bud_bud_f) > 0 and len(bud_act_f) > 0:
            bva_group = st.radio(
                "Group by", options=["Function", "Object", "Fund"],
                index=0, horizontal=True, key="bva_group"
            )

            bva = budget_vs_actuals(bud_bud_f, bud_act_f, bva_group)

            # Flag lines exceeding budget authority
            exceeding = bva[bva["Available"] < 0]
            if len(exceeding) > 0:
                st.warning(f"{len(exceeding)} {bva_group.lower()}(s) have expenditures + encumbrances exceeding budget authority.")

            # Stacked horizontal bar
            top_bva = bva[bva["Adjusted_Budget"] > 0].head(15)
            fig_bva = go.Figure()
            fig_bva.add_trace(go.Bar(
                name="YTD Actuals", y=top_bva["Name"], x=top_bva["YTD_Actuals"],
                orientation="h", marker_color="#245d62",
                hovertemplate="%{y}<br>YTD: $%{x:,.0f}<extra></extra>"
            ))
            fig_bva.add_trace(go.Bar(
                name="Encumbrance", y=top_bva["Name"], x=top_bva["Encumbrance"],
                orientation="h", marker_color="#edc872",
                hovertemplate="%{y}<br>Enc: $%{x:,.0f}<extra></extra>"
            ))
            fig_bva.add_trace(go.Bar(
                name="Available", y=top_bva["Name"], x=top_bva["Available"].clip(lower=0),
                orientation="h", marker_color="#f0f0f0", marker_line=dict(color="#245d62", width=1),
                hovertemplate="%{y}<br>Available: $%{x:,.0f}<extra></extra>"
            ))
            fig_bva.update_layout(
                **plotly_layout(barmode="stack", height=max(300, len(top_bva) * 30),
                yaxis=dict(autorange="reversed", gridcolor="#e5e7eb"),
                legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1)),
            )
            st.plotly_chart(fig_bva, width="stretch")

            # Full table
            bva_display = bva[[bva_group, "Adjusted_Budget", "YTD_Actuals", "Encumbrance",
                            "Available", "Pct_Used", "Budget_FTE", "Actuals_FTE"]].copy()
            bva_display.columns = [bva_group, "Budget", "YTD Actuals", "Encumbrance",
                                "Available", "% Used", "Budget FTE", "Actual FTE"]
            st.dataframe(
                bva_display.style.format({
                    "Budget": fmt_currency, "YTD Actuals": fmt_currency,
                    "Encumbrance": fmt_currency, "Available": fmt_currency,
                    "% Used": "{:.1f}%", "Budget FTE": "{:,.1f}", "Actual FTE": "{:,.1f}"
                }).map(
                    lambda v: "color: #c64c43; font-weight: 600" if isinstance(v, (int, float)) and v < 0 else "",
                    subset=["Available"]
                ),
                width="stretch", height=min(500, len(bva_display) * 35 + 60)
            )

        # ── CSV Export ────────────────────────────────────────────────────────
        st.markdown("---")
        st.markdown('<div class="section-header">Budget Authority Export</div>', unsafe_allow_html=True)

        if selected_entity != "— All Entities —":
            bud_raw_vals = st.toggle(
                "Raw numeric values in downloads", key="bud_export_raw",
                help="Applies to the downloads. On: unformatted numbers for pivoting/analysis. Off: accounting format ($1,234.56 / parentheses for negatives). The previews always sort by value."
            )
            # Numeric frames for the on-screen previews (sortable); the
            # *_export frames are what the download buttons send.
            exp_budget_report = build_budget_report(bud_raw, selected_entity, "E", raw=True)
            rev_budget_report = build_budget_report(bud_raw, selected_entity, "R", raw=True)
            exp_budget_export = exp_budget_report if bud_raw_vals else format_budget_report(exp_budget_report)
            rev_budget_export = rev_budget_report if bud_raw_vals else format_budget_report(rev_budget_report)

            entity_short = selected_entity.replace(" ", "_").replace("/", "-")
            fy_code = fy_key_to_code(selected_fy[0]) if selected_fy else "xxxx"

            bc1, bc2 = st.columns(2)
            with bc1:
                st.markdown(f"**Expenditure Budget** — {len(exp_budget_report):,} lines")
                if len(exp_budget_report) > 0:
                    st.dataframe(exp_budget_report, column_config=numeric_column_config(exp_budget_report),
                                 width="stretch", height=300)
                    e1, e2 = st.columns(2)
                    with e1:
                        st.download_button(
                            "Exp Budget CSV",
                            data=exp_budget_export.to_csv(index=False),
                            file_name=f"{entity_short}_fy{fy_code}_exp_budget.csv",
                            mime="text/csv", key="dl_bud_exp_csv"
                        )
                    with e2:
                        st.download_button(
                            "Exp Budget Excel",
                            data=to_excel_download(exp_budget_export, "Exp Budget"),
                            file_name=f"{entity_short}_fy{fy_code}_exp_budget.xlsx",
                            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            key="dl_bud_exp_xlsx"
                        )

            with bc2:
                st.markdown(f"**Revenue Budget** — {len(rev_budget_report):,} lines")
                if len(rev_budget_report) > 0:
                    st.dataframe(rev_budget_report, column_config=numeric_column_config(rev_budget_report),
                                 width="stretch", height=300)
                    r1, r2 = st.columns(2)
                    with r1:
                        st.download_button(
                            "Rev Budget CSV",
                            data=rev_budget_export.to_csv(index=False),
                            file_name=f"{entity_short}_fy{fy_code}_rev_budget.csv",
                            mime="text/csv", key="dl_bud_rev_csv"
                        )
                    with r2:
                        st.download_button(
                            "Rev Budget Excel",
                            data=to_excel_download(rev_budget_export, "Rev Budget"),
                            file_name=f"{entity_short}_fy{fy_code}_rev_budget.xlsx",
                            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            key="dl_bud_rev_xlsx"
                        )
        else:
            st.info("Select a specific entity in the sidebar to generate budget authority CSV exports.")


    # ══════════════════════════════════════════════════════════════════════════════
    # TAB 4: ACTUALS
    # ══════════════════════════════════════════════════════════════════════════════
    elif st.session_state.active_tab == "Actuals":

        st.markdown('<div class="section-header">Actuals Analysis & Export</div>', unsafe_allow_html=True)

        act_act_f, act_bud_f, act_acct_type = render_tab_filters(
            "actuals", act_global, bud_global, dims=FILTER_DIMS, show_acct_type=True
        )
        act_acct_label = "Expenditure" if act_acct_type == "E" else "Revenue"

        # ── KPIs ─────────────────────────────────────────────────────────────
        act_budget_t = act_bud_f["Adjusted Amt"].sum() if len(act_bud_f) > 0 else 0
        act_ytd_t = act_act_f["Actuals YTDAmount"].sum() if len(act_act_f) > 0 else 0
        act_enc_t = act_act_f["Actuals Encumbrance"].sum() if len(act_act_f) > 0 else 0
        act_bal_t = act_budget_t - act_ytd_t - act_enc_t
        act_pct = (act_ytd_t / act_budget_t * 100) if act_budget_t else 0
        act_comm = ((act_ytd_t + act_enc_t) / act_budget_t * 100) if act_budget_t else 0

        ak1, ak2, ak3, ak4, ak5, ak6 = st.columns(6)
        ak1.metric("Adjusted Budget", fmt_currency(act_budget_t, compact=True))
        ak2.metric("YTD Actuals", fmt_currency(act_ytd_t, compact=True))
        ak3.metric("Encumbrance", fmt_currency(act_enc_t, compact=True))
        ak4.metric("Available Balance", fmt_currency(act_bal_t, compact=True))
        ak5.metric("% Spent", fmt_pct(act_pct))
        ak6.metric("% Committed", fmt_pct(act_comm))

        # ── Expenditure by Fund (donut + table) ──────────────────────────────
        st.markdown("---")
        st.markdown("#### Spend Distribution")

        if len(act_act_f) > 0:
            act_statewide = selected_entity == "— All Entities —"
            spend_options = ["Fund", "Function", "Object"] + (
                ["Budget Entity"] if act_statewide else [])
            # "Budget Entity" only exists statewide; forget it if an entity
            # was picked since, or the radio would hold a value it can't show.
            if st.session_state.get("act_spend_group") not in spend_options:
                st.session_state.pop("act_spend_group", None)
            spend_group = st.radio(
                "View by", options=spend_options,
                index=0, horizontal=True, key="act_spend_group"
            )

            spend_data = act_act_f.groupby(spend_group, observed=True).agg(
                YTD=("Actuals YTDAmount", "sum"),
                Enc=("Actuals Encumbrance", "sum"),
            ).reset_index()
            spend_data["Name"] = spend_data[spend_group].apply(extract_name)
            # The table keeps negative rows (a large negative is as much an
            # outlier as a large positive); only all-zero rows are dropped.
            # A donut can't draw negative slices, so it filters them itself.
            spend_data = spend_data[spend_data["YTD"] != 0].sort_values("YTD", ascending=False)
            total_spend = spend_data["YTD"].sum()
            spend_data["Pct"] = spend_data["YTD"] / total_spend * 100 if total_spend else np.nan

            sc1, sc2 = st.columns([2, 3])
            with sc1:
                top_donut = spend_data[spend_data["YTD"] > 0].head(10)
                fig_d = go.Figure(go.Pie(
                    labels=top_donut["Name"], values=top_donut["YTD"],
                    hole=0.35, textinfo="label+percent", textposition="outside",
                    marker=dict(colors=["#245d62", "#c64c43", "#edc872", "#f4784e", "#1a474b",
                                        "#5a9ea3", "#8fae5f", "#d4956a", "#b85a3a", "#7a8c6e"]),
                    hovertemplate="%{label}<br>$%{value:,.0f}<br>%{percent}<extra></extra>"
                ))
                fig_d.update_layout(**plotly_layout(height=400, showlegend=False,
                                    margin=dict(l=120, r=120, t=10, b=30)))
                st.plotly_chart(fig_d, width="stretch")

            with sc2:
                # All rows now (it scrolls), not just the top 15 — with
                # Budget Entity in play the outlier has to be findable.
                sd = spend_data[[spend_group, "YTD", "Enc", "Pct"]].reset_index(drop=True)
                sd.columns = [spend_group, "YTD Actuals", "Encumbrance", "% of Total"]
                # on_select="rerun" turns the grid into an input: ticking a
                # row reruns the script and the event says which row.
                spend_event = st.dataframe(sd.style.format({
                    "YTD Actuals": fmt_currency, "Encumbrance": fmt_currency, "% of Total": "{:.1f}%"
                }), width="stretch", height=min(400, len(sd) * 35 + 60),
                    on_select="rerun", selection_mode="single-row",
                    key=f"act_spend_tbl_{spend_group}")
                st.caption("Tick a row to drill into it.")

            spend_pick = selected_row_value(spend_event, sd, spend_group)
            if spend_pick is not None:
                render_drill(act_act_f, act_bud_f, spend_group, spend_pick,
                             act_acct_type, key="act_spend_drill",
                             statewide=act_statewide, src_tab="actuals")

        # ── Budget vs Actuals by Function ────────────────────────────────────
        st.markdown("---")
        st.markdown("#### Budget vs. Actuals by Function")

        if len(act_act_f) > 0 and len(act_bud_f) > 0:
            func_m = budget_vs_actuals(act_bud_f, act_act_f, "Function")

            top_func = func_m[func_m["Adjusted_Budget"] > 0].head(12)
            fig_fb = go.Figure()
            fig_fb.add_trace(go.Bar(
                name="YTD Actuals", y=top_func["Name"], x=top_func["YTD_Actuals"],
                orientation="h", marker_color="#245d62",
                hovertemplate="%{y}<br>YTD: $%{x:,.0f}<extra></extra>"
            ))
            fig_fb.add_trace(go.Bar(
                name="Encumbrance", y=top_func["Name"], x=top_func["Encumbrance"],
                orientation="h", marker_color="#edc872",
                hovertemplate="%{y}<br>Enc: $%{x:,.0f}<extra></extra>"
            ))
            fig_fb.add_trace(go.Bar(
                name="Available", y=top_func["Name"], x=top_func["Available"].clip(lower=0),
                orientation="h", marker_color="#f0f0f0", marker_line=dict(color="#245d62", width=1),
                hovertemplate="%{y}<br>Available: $%{x:,.0f}<extra></extra>"
            ))
            fig_fb.update_layout(
                **plotly_layout(barmode="stack", height=max(300, len(top_func) * 32),
                yaxis=dict(autorange="reversed", gridcolor="#e5e7eb"),
                legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1)),
            )
            st.plotly_chart(fig_fb, width="stretch")

            func_tbl = func_m[["Function", "Adjusted_Budget", "YTD_Actuals", "Encumbrance",
                               "Available", "Pct_Used"]].rename(columns={
                "Adjusted_Budget": "Adjusted Budget", "YTD_Actuals": "YTD Actuals",
                "Pct_Used": "% Used (Act+Enc)"
            }).reset_index(drop=True)
            func_event = st.dataframe(
                func_tbl.style.format({
                    "Adjusted Budget": fmt_currency, "YTD Actuals": fmt_currency,
                    "Encumbrance": fmt_currency, "Available": fmt_currency,
                    "% Used (Act+Enc)": "{:.1f}%"
                }).map(
                    lambda v: "color: #c64c43; font-weight: 600" if isinstance(v, (int, float)) and v < 0 else "",
                    subset=["Available"]
                ),
                width="stretch", height=min(500, len(func_m) * 35 + 60),
                on_select="rerun", selection_mode="single-row", key="act_func_tbl"
            )
            st.caption("Tick a row to drill into it.")
            func_pick = selected_row_value(func_event, func_tbl, "Function")
            if func_pick is not None:
                render_drill(act_act_f, act_bud_f, "Function", func_pick,
                             act_acct_type, key="act_func_drill",
                             statewide=selected_entity == "— All Entities —",
                             src_tab="actuals")

        # ── CSV Exports ──────────────────────────────────────────────────────
        st.markdown("---")
        st.markdown('<div class="section-header">Actuals Export</div>', unsafe_allow_html=True)

        if selected_entity != "— All Entities —":
            act_raw_vals = st.toggle(
                "Raw numeric values in downloads", key="act_export_raw",
                help="Applies to the downloads. On: unformatted numbers for pivoting/analysis. Off: accounting format ($1,234.56 / parentheses for negatives). The previews always sort by value."
            )

            entity_short = selected_entity.replace(" ", "_").replace("/", "-")
            fy_code = fy_key_to_code(selected_fy[0]) if selected_fy else "xxxx"
            period_code = selected_period.lower() if selected_period else "all"

            exp_act_report = build_actuals_report(act_global, bud_global, selected_entity, "E", raw=True)
            rev_act_report = build_actuals_report(act_global, bud_global, selected_entity, "R", raw=True)
            exp_act_export = exp_act_report if act_raw_vals else format_actuals_report(exp_act_report)
            rev_act_export = rev_act_report if act_raw_vals else format_actuals_report(rev_act_report)

            ac1, ac2 = st.columns(2)
            with ac1:
                st.markdown(f"**Expenditure Actuals** — {len(exp_act_report):,} lines")
                if len(exp_act_report) > 0:
                    st.dataframe(exp_act_report, column_config=numeric_column_config(exp_act_report),
                                 width="stretch", height=300)
                    ae1, ae2 = st.columns(2)
                    with ae1:
                        st.download_button(
                            "Exp Actuals CSV",
                            data=exp_act_export.to_csv(index=False),
                            file_name=f"{entity_short}_fy{fy_code}_{period_code}_exp.csv",
                            mime="text/csv", key="dl_act_exp_csv"
                        )
                    with ae2:
                        st.download_button(
                            "Exp Actuals Excel",
                            data=to_excel_download(exp_act_export, "Expenditures"),
                            file_name=f"{entity_short}_fy{fy_code}_{period_code}_exp.xlsx",
                            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            key="dl_act_exp_xlsx"
                        )

            with ac2:
                st.markdown(f"**Revenue Actuals** — {len(rev_act_report):,} lines")
                if len(rev_act_report) > 0:
                    st.dataframe(rev_act_report, column_config=numeric_column_config(rev_act_report),
                                 width="stretch", height=300)
                    ar1, ar2 = st.columns(2)
                    with ar1:
                        st.download_button(
                            "Rev Actuals CSV",
                            data=rev_act_export.to_csv(index=False),
                            file_name=f"{entity_short}_fy{fy_code}_{period_code}_rev.csv",
                            mime="text/csv", key="dl_act_rev_csv"
                        )
                    with ar2:
                        st.download_button(
                            "Rev Actuals Excel",
                            data=to_excel_download(rev_act_export, "Revenue"),
                            file_name=f"{entity_short}_fy{fy_code}_{period_code}_rev.xlsx",
                            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            key="dl_act_rev_xlsx"
                        )
        else:
            st.info("Select a specific entity in the sidebar to generate actuals CSV exports.")


    # ══════════════════════════════════════════════════════════════════════════════
    # TAB 2 (in the nav): PODHOC — custom report builder
    # ══════════════════════════════════════════════════════════════════════════════
    elif st.session_state.active_tab == TAB_PODHOC:

        st.markdown('<div class="section-header">PODhoc · Custom Report Builder</div>', unsafe_allow_html=True)
        st.caption(
            "Compose a report from any combination of row dimensions and measures, "
            "scoped by the sidebar (entity · fiscal year · period) and the filters "
            "below. Group by Budget Entity with '— All Entities —' selected for "
            "statewide comparisons."
        )

        # ── Link to this report (replaces the old "Saved reports") ───────────
        with st.expander("🔗 Link to this report", expanded=False):
            st.code(share_link(), language=None, wrap_lines=True)
            st.caption(
                "This link reproduces this exact report — sidebar scope, rows, "
                "measures, filters. Copy it (icon at right), bookmark it, or send "
                "it. It always shows current data. On Hugging Face, the browser "
                "bar shows the Space page, which doesn't carry settings, so use "
                "this link — or open the app directly at its .hf.space address, "
                "where the address bar updates as you work.")

        # ── Configuration ────────────────────────────────────────────────────
        # Seed defaults via session state (not widget default=) so the URL
        # loader and the ◀ ▶ callbacks can write these keys without the
        # default-vs-session-state warning.
        st.session_state.setdefault("rb_dims", list(RB_DEFAULT_DIMS))
        st.session_state.setdefault("rb_measures", list(RB_DEFAULT_MEASURES))

        cfg1, cfg2 = st.columns([2, 3])
        with cfg1:
            row_dims = st.multiselect(
                "Row dimensions", options=REPORT_DIM_OPTIONS,
                key="rb_dims",
                help="Pick the dimensions here; set their order with ◀ ▶ below.")
        with cfg2:
            measures = st.multiselect(
                "Measures", options=list(MEASURE_SPECS), key="rb_measures",
                help="Columns appear in the order you select them. Available "
                     "Balance and Burn % derive from Adjusted Budget, YTD, and "
                     "Encumbrance even when those aren't displayed.")

        render_dim_order(row_dims)

        rb_act_f, rb_bud_f, rb_acct_type = render_tab_filters(
            "builder", act_global, bud_global, dims=FILTER_DIMS, show_acct_type=True
        )

        oc1, oc2, oc3 = st.columns([1, 2, 3])
        with oc1:
            include_totals = st.checkbox("Totals row", key="rb_totals")
        with oc2:
            rb_raw_vals = st.toggle(
                "Raw numeric values in downloads", key="rb_raw_vals",
                help="Applies to the CSV/Excel downloads. On: unformatted "
                     "numbers for pivoting/analysis. Off: accounting format "
                     "($1,234.56 / parentheses for negatives). The table on "
                     "screen always sorts by value either way.")

        if not row_dims:
            st.info("Pick at least one row dimension to build the report.")
        elif not measures:
            st.info("Pick at least one measure.")
        else:
            # One numeric frame feeds both outputs: the screen shows it as
            # numbers (so header clicks sort by value); downloads get the
            # accounting strings unless "raw" is on.
            report = build_custom_report(
                rb_act_f, rb_bud_f, row_dims, measures,
                raw=True, totals=include_totals)
            report_export = report if rb_raw_vals else format_custom_report(report)

            # Never let missing actuals pass as blank cells. Only matters
            # when an actuals measure (or a derived one) is on screen.
            wants_actuals = any(MEASURE_SPECS[m][0] in ("act", "derived") for m in measures)
            if wants_actuals and len(rb_bud_f) > 0 and len(rb_act_f) == 0:
                funnel = actuals_funnel(
                    act_raw,
                    selected_entity if selected_entity != "— All Entities —" else None,
                    selected_period, selected_status, rb_acct_type)
                funnel_txt = " → ".join(f"{label}: {n:,}" for label, n in funnel)
                st.warning(
                    f"No actuals rows for {entity_label} · {fy_label} · {period_label} "
                    f"· account type {rb_acct_type}. Actuals columns are blank and "
                    f"Available Balance equals Adjusted Budget — that is missing data, "
                    f"not zero spending.\n\nRow counts: {funnel_txt}"
                    + ("\n\n(Dimension filters below may also be excluding rows.)"
                       if funnel and funnel[-1][1] > 0 else ""))

            st.markdown(f"**{len(report):,} rows** · {entity_label} · {fy_label} · {period_label}")
            st.caption("Click a column header to sort — money columns sort by amount.")
            st.dataframe(report, column_config=numeric_column_config(report),
                         width="stretch", height=500)

            entity_short = (selected_entity.replace(" ", "_").replace("/", "-")
                            if selected_entity != "— All Entities —" else "statewide")
            fy_code = fy_key_to_code(selected_fy[0]) if selected_fy else "xxxx"
            period_code = selected_period.lower() if selected_period else "all"
            base_name = f"{entity_short}_fy{fy_code}_{period_code}_custom"

            d1, d2 = st.columns(2)
            with d1:
                st.download_button(
                    "Custom Report CSV",
                    data=report_export.to_csv(index=False),
                    file_name=f"{base_name}.csv",
                    mime="text/csv", key="rb_dl_csv")
            with d2:
                st.download_button(
                    "Custom Report Excel",
                    data=to_excel_download(report_export, "Custom Report"),
                    file_name=f"{base_name}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    key="rb_dl_xlsx")


    # ══════════════════════════════════════════════════════════════════════════════
    # TAB 6: TRENDS
    # ══════════════════════════════════════════════════════════════════════════════
    elif st.session_state.active_tab == "Trends":

        st.markdown('<div class="section-header">Multi-Year Trends</div>', unsafe_allow_html=True)
        st.caption(
            f"Longitudinal view for the sidebar's entity scope ({entity_label}). "
            "The year range and actuals period are set here — the sidebar's fiscal "
            "year and reporting period don't apply to this tab. First load of a "
            "new year range downloads and summarizes each year once; repeat views "
            "are cached."
        )

        if len(ALL_FY_KEYS) < 2:
            st.info("Multi-year trends need at least two fiscal years in the registry.")
        else:
            default_start = ALL_FY_KEYS[max(0, len(ALL_FY_KEYS) - 10)]
            yr_lo, yr_hi = st.select_slider(
                "Fiscal year range",
                options=ALL_FY_KEYS,
                value=(default_start, ALL_FY_KEYS[-1]),
                format_func=lambda k: FY_LABELS.get(k, str(k)),
                key="tr_years",
            )
            trend_years = [k for k in ALL_FY_KEYS if yr_lo <= k <= yr_hi]

            if len(trend_years) < 2:
                st.info("Select a range of at least two fiscal years.")
            else:
                tdata = load_trend_data(trend_years)

                def _scope(df):
                    if (selected_entity != "— All Entities —" and len(df) > 0
                            and "Budget Entity" in df.columns):
                        return df[df["Budget Entity"] == selected_entity]
                    return df

                at_all = _scope(tdata["act_totals"])
                bt_all = _scope(tdata["bud_totals"])

                if len(at_all) == 0 and len(bt_all) == 0:
                    st.warning(f"No data found for {entity_label} in this year range.")
                else:
                    # Offer every quarter that has reports, including ones an
                    # entity covered with monthly filings.
                    filed = (set(at_all["Reporting Period"].dropna().astype(str))
                             if len(at_all) > 0 else set())
                    filed |= {f"Q{(period_end_month(x) + 2) // 3:02d}"
                              for x in filed if period_end_month(x)}
                    periods_available = sorted(filed, key=lambda x: (not x.startswith("Q"), x))
                    period_options = periods_available + ["Latest per year"]
                    default_idx = (periods_available.index("Q04")
                                   if "Q04" in periods_available
                                   else len(period_options) - 1)
                    period_mode = st.radio(
                        "Actuals period", options=period_options,
                        index=default_idx, horizontal=True, key="tr_period",
                        help="Compare the same quarter across years for apples-to-"
                             "apples; 'Latest per year' uses whatever each year has."
                    )
                    if period_mode == "Latest per year":
                        st.caption(
                            "Note: 'Latest per year' can mix quarters — closed years "
                            "show Q4 while the current year shows its most recent "
                            "submitted period."
                        )

                    at = filter_trend_period(at_all, period_mode)
                    totals = build_trend_totals(at, bt_all, trend_years)
                    x_labels = totals["FY Label"].tolist()

                    # ── Revenue vs Expenditure trend ──────────────────────────
                    st.markdown("#### Revenue vs. Expenditure")
                    fig_t1 = go.Figure()
                    fig_t1.add_trace(go.Scatter(
                        name="Revenue YTD", x=x_labels, y=totals["Revenue YTD"],
                        mode="lines+markers", line=dict(color="#245d62", width=2.5),
                        hovertemplate="%{x}<br>Revenue YTD: $%{y:,.0f}<extra></extra>"
                    ))
                    fig_t1.add_trace(go.Scatter(
                        name="Expenditure YTD", x=x_labels, y=totals["Expenditure YTD"],
                        mode="lines+markers", line=dict(color="#edc872", width=2.5),
                        hovertemplate="%{x}<br>Expenditure YTD: $%{y:,.0f}<extra></extra>"
                    ))
                    fig_t1.add_trace(go.Scatter(
                        name="Expenditure Budget", x=x_labels, y=totals["Expenditure Budget"],
                        mode="lines+markers", line=dict(color="#1a474b", width=1.5, dash="dash"),
                        hovertemplate="%{x}<br>Exp Budget: $%{y:,.0f}<extra></extra>"
                    ))
                    fig_t1.update_layout(
                        **plotly_layout(height=380,
                        legend=dict(orientation="h", yanchor="bottom", y=1.02,
                                    xanchor="right", x=1))
                    )
                    st.plotly_chart(fig_t1, width="stretch")

                    # ── FTE trend ─────────────────────────────────────────────
                    st.markdown("#### FTE")
                    fig_t2 = go.Figure()
                    fig_t2.add_trace(go.Scatter(
                        name="Budget FTE", x=x_labels, y=totals["Budget FTE"],
                        mode="lines+markers", line=dict(color="#245d62", width=1.5, dash="dash"),
                        hovertemplate="%{x}<br>Budget FTE: %{y:,.1f}<extra></extra>"
                    ))
                    fig_t2.add_trace(go.Scatter(
                        name="Actuals FTE", x=x_labels, y=totals["Actuals FTE"],
                        mode="lines+markers", line=dict(color="#8fae5f", width=2.5),
                        hovertemplate="%{x}<br>Actuals FTE: %{y:,.1f}<extra></extra>"
                    ))
                    fig_t2.update_layout(
                        **plotly_layout(height=320,
                        legend=dict(orientation="h", yanchor="bottom", y=1.02,
                                    xanchor="right", x=1))
                    )
                    st.plotly_chart(fig_t2, width="stretch")

                    # ── Breakdown trend (Fund / Function) ─────────────────────
                    st.markdown("#### Breakdown Over Time")
                    bc1, bc2 = st.columns([1, 1])
                    with bc1:
                        tr_dim = st.radio("Break down by", options=["Fund", "Function"],
                                          horizontal=True, key="tr_dim")
                    with bc2:
                        tr_acct = st.radio(
                            "Account type", options=["E", "R"],
                            format_func=lambda x: "Expenditure" if x == "E" else "Revenue",
                            horizontal=True, key="tr_acct")

                    src = _scope(tdata["act_fund" if tr_dim == "Fund" else "act_func"])
                    src = filter_trend_period(src, period_mode)
                    if len(src) > 0:
                        src = src[src["Account Type"] == tr_acct]

                    if len(src) == 0:
                        st.info("No actuals in this scope for the breakdown.")
                    else:
                        rank = (src.groupby(tr_dim, observed=True)["YTD"].sum()
                                .sort_values(ascending=False))
                        series_options = [v for v in rank.index]
                        sel = st.multiselect(
                            f"{tr_dim}s to plot", options=series_options,
                            default=series_options[:6],
                            key=f"tr_series_{tr_dim}_{tr_acct}",
                            help="Defaults to the largest by total YTD across the range.")

                        if sel:
                            fig_t3 = go.Figure()
                            for val in sel:
                                d = (src[src[tr_dim] == val]
                                     .groupby("FY")["YTD"].sum())
                                ys = [d.get(fy, np.nan) for fy in trend_years]
                                fig_t3.add_trace(go.Scatter(
                                    name=extract_name(val),
                                    x=[FY_LABELS.get(fy, str(fy)) for fy in trend_years],
                                    y=ys, mode="lines+markers",
                                    hovertemplate="%{x}<br>" + extract_name(val)
                                                  + ": $%{y:,.0f}<extra></extra>"
                                ))
                            fig_t3.update_layout(
                                **plotly_layout(height=420,
                                legend=dict(orientation="h", yanchor="bottom",
                                            y=1.02, xanchor="right", x=1))
                            )
                            st.plotly_chart(fig_t3, width="stretch")

                    # ── Trend table + export ──────────────────────────────────
                    st.markdown("---")
                    st.markdown('<div class="section-header">Trend Table</div>',
                                unsafe_allow_html=True)

                    table_cols = ["FY Label", "Revenue Budget", "Revenue YTD",
                                  "Expenditure Budget", "Expenditure YTD",
                                  "Encumbrance", "% Spent", "Exp YoY %",
                                  "Budget FTE", "Actuals FTE"]
                    tdisp = totals[table_cols].rename(columns={"FY Label": "Fiscal Year"})
                    st.dataframe(
                        tdisp.style.format({
                            "Revenue Budget": fmt_currency, "Revenue YTD": fmt_currency,
                            "Expenditure Budget": fmt_currency, "Expenditure YTD": fmt_currency,
                            "Encumbrance": fmt_currency, "% Spent": "{:.1f}%",
                            "Exp YoY %": "{:+.1f}%",
                            "Budget FTE": "{:,.1f}", "Actuals FTE": "{:,.1f}",
                        }, na_rep="—"),
                        width="stretch",
                        height=min(500, len(tdisp) * 35 + 60)
                    )
                    st.caption("Exports carry numeric values (ready to pivot).")

                    entity_short = (selected_entity.replace(" ", "_").replace("/", "-")
                                    if selected_entity != "— All Entities —" else "statewide")
                    period_code = (period_mode.lower().replace(" ", "_")
                                   if period_mode else "all")
                    base_name = (f"{entity_short}_fy{fy_key_to_code(yr_lo)}"
                                 f"-{fy_key_to_code(yr_hi)}_{period_code}_trend")

                    td1, td2 = st.columns(2)
                    with td1:
                        st.download_button(
                            "Trend CSV",
                            data=totals.drop(columns=["FY"]).to_csv(index=False),
                            file_name=f"{base_name}.csv",
                            mime="text/csv", key="tr_dl_csv")
                    with td2:
                        st.download_button(
                            "Trend Excel",
                            data=to_excel_download(totals.drop(columns=["FY"]), "Trend"),
                            file_name=f"{base_name}.xlsx",
                            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            key="tr_dl_xlsx")


    # ══════════════════════════════════════════════════════════════════════════════
    # TAB 7: SALARY & BENEFITS
    # ══════════════════════════════════════════════════════════════════════════════
    elif st.session_state.active_tab == "Salary & Benefits":

        st.markdown('<div class="section-header">Salary & Benefits Analysis</div>', unsafe_allow_html=True)

        # Filter to expenditures only, salary/benefits/contracted objects.
        # .copy() is REQUIRED here: classification columns are assigned below,
        # and the parent frames are shared cache_resource objects.
        sal_act = act_global[act_global["Account Type"] == "E"].copy() if len(act_global) > 0 else pd.DataFrame()
        sal_bud = bud_global[bud_global["Account Type"] == "E"].copy() if len(bud_global) > 0 else pd.DataFrame()

        # Add classification columns
        if len(sal_act) > 0:
            sal_act["Obj_Category"] = sal_act["Object"].apply(classify_object_category)
            sal_act["Func_Category"] = sal_act["Function"].apply(classify_function_category)
        if len(sal_bud) > 0:
            sal_bud["Obj_Category"] = sal_bud["Object"].apply(classify_object_category)
            sal_bud["Func_Category"] = sal_bud["Function"].apply(classify_function_category)

        # Tab-level filters (Fund, Function, Location)
        with st.expander("Filters", expanded=False):
            sf1, sf2, sf3 = st.columns(3)
            with sf1:
                sal_funds = st.multiselect("Fund", get_unique_values(sal_act, sal_bud, "Fund"),
                                            default=[], key="sal_fund")
            with sf2:
                sal_funcs = st.multiselect("Function", get_unique_values(sal_act, sal_bud, "Function"),
                                            default=[], key="sal_func")
            with sf3:
                sal_locs = st.multiselect("Location", get_unique_values(sal_act, sal_bud, "Location"),
                                        default=[], key="sal_loc")

        sal_filters = {}
        if sal_funds: sal_filters["Fund"] = sal_funds
        if sal_funcs: sal_filters["Function"] = sal_funcs
        if sal_locs: sal_filters["Location"] = sal_locs

        sal_act = apply_dim_filters(sal_act, sal_filters)
        sal_bud = apply_dim_filters(sal_bud, sal_filters)

        # ── Salary / Benefits / Contracted breakdown ─────────────────────────
        st.markdown("#### Expenditure Composition")

        if len(sal_act) > 0:
            comp = sal_act.groupby("Obj_Category", observed=True).agg(
                YTD=("Actuals YTDAmount", "sum"), Enc=("Actuals Encumbrance", "sum")
            ).reset_index()
            comp["Total"] = comp["YTD"] + comp["Enc"]
            comp = comp.sort_values("YTD", ascending=False)
            grand_total = comp["YTD"].sum()
            comp["Pct"] = comp["YTD"] / grand_total * 100

            comp_bud = sal_bud.groupby("Obj_Category", observed=True).agg(
                Budget=("Adjusted Amt", "sum")
            ).reset_index() if len(sal_bud) > 0 else pd.DataFrame(columns=["Obj_Category", "Budget"])

            comp = fillna_numeric(comp.merge(comp_bud, on="Obj_Category", how="left"))
            comp["Pct_Used"] = ((comp["YTD"] + comp["Enc"]) / comp["Budget"].replace(0, np.nan) * 100)

            # KPI cards for salary / benefits / contracted
            sal_row = comp[comp["Obj_Category"] == "Salaries"]
            ben_row = comp[comp["Obj_Category"] == "Benefits"]
            con_row = comp[comp["Obj_Category"] == "Contracted Services"]

            sk1, sk2, sk3, sk4 = st.columns(4)
            sk1.metric("Salary YTD",
                        fmt_currency(sal_row["YTD"].sum() if len(sal_row) > 0 else 0, compact=True),
                        delta=f"{sal_row['Pct'].sum():.0f}% of total" if len(sal_row) > 0 else None,
                        delta_color="off")
            sk2.metric("Benefits YTD",
                        fmt_currency(ben_row["YTD"].sum() if len(ben_row) > 0 else 0, compact=True),
                        delta=f"{ben_row['Pct'].sum():.0f}% of total" if len(ben_row) > 0 else None,
                        delta_color="off")
            sk3.metric("Contracted Svcs YTD",
                        fmt_currency(con_row["YTD"].sum() if len(con_row) > 0 else 0, compact=True),
                        delta=f"{con_row['Pct'].sum():.0f}% of total" if len(con_row) > 0 else None,
                        delta_color="off")
            sk4.metric("All Other YTD",
                        fmt_currency(grand_total - sal_row["YTD"].sum() - ben_row["YTD"].sum() - con_row["YTD"].sum(), compact=True))

            # Composition bar
            fig_comp = go.Figure(go.Bar(
                x=comp["YTD"], y=comp["Obj_Category"], orientation="h",
                text=comp["Pct"].apply(lambda v: f"{v:.1f}%"),
                textposition="auto",
                marker_color=["#245d62", "#c64c43", "#edc872", "#f4784e",
                            "#1a474b", "#8fae5f", "#d4956a"][:len(comp)],
                hovertemplate="%{y}<br>YTD: $%{x:,.0f}<extra></extra>"
            ))
            fig_comp.update_layout(**plotly_layout(height=max(200, len(comp) * 40),
                                    yaxis=dict(autorange="reversed"), xaxis_title=""))
            st.plotly_chart(fig_comp, width="stretch")

            st.dataframe(comp[["Obj_Category", "Budget", "YTD", "Enc", "Pct", "Pct_Used"]].rename(columns={
                "Obj_Category": "Category", "Pct": "% of Total Exp", "Pct_Used": "% of Budget Used"
            }).style.format({
                "Budget": fmt_currency, "YTD": fmt_currency, "Enc": fmt_currency,
                "% of Total Exp": "{:.1f}%", "% of Budget Used": "{:.1f}%"
            }), width="stretch")

        # ── FTE Analysis ─────────────────────────────────────────────────────
        st.markdown("---")
        st.markdown("#### FTE: Budget vs. Actual")

        # Focus on salary objects (51xxx) which carry FTE
        sal_fte_act = sal_act[sal_act["Obj_Category"] == "Salaries"] if len(sal_act) > 0 else pd.DataFrame()
        sal_fte_bud = sal_bud[sal_bud["Obj_Category"] == "Salaries"] if len(sal_bud) > 0 else pd.DataFrame()

        if len(sal_fte_bud) > 0 or len(sal_fte_act) > 0:
            fte_bud_total = sal_fte_bud["Adjusted FTE"].sum() if len(sal_fte_bud) > 0 else 0
            fte_act_total = sal_fte_act["Actuals FTE"].sum() if len(sal_fte_act) > 0 else 0
            fte_diff = fte_act_total - fte_bud_total

            fk1, fk2, fk3 = st.columns(3)
            fk1.metric("Budgeted FTE", f"{fte_bud_total:,.1f}")
            fk2.metric("Actual FTE", f"{fte_act_total:,.1f}")
            fk3.metric("Variance", f"{fte_diff:+,.1f}",
                        delta_color="inverse" if fte_diff > 0 else "normal")

            # FTE by Job Class
            st.markdown("**FTE by Job Class**")

            fte_bud_jc = sal_fte_bud.groupby("Job Class", observed=True).agg(
                Budget_FTE=("Adjusted FTE", "sum"),
                Budget_Salary=("Adjusted Amt", "sum"),
            ).reset_index() if len(sal_fte_bud) > 0 else pd.DataFrame(columns=["Job Class", "Budget_FTE", "Budget_Salary"])

            fte_act_jc = sal_fte_act.groupby("Job Class", observed=True).agg(
                Actual_FTE=("Actuals FTE", "sum"),
                Actual_Salary=("Actuals YTDAmount", "sum"),
            ).reset_index() if len(sal_fte_act) > 0 else pd.DataFrame(columns=["Job Class", "Actual_FTE", "Actual_Salary"])

            fte_jc = fillna_numeric(fte_bud_jc.merge(fte_act_jc, on="Job Class", how="outer"))
            fte_jc["FTE_Variance"] = fte_jc["Actual_FTE"] - fte_jc["Budget_FTE"]
            fte_jc["Avg_Salary_Budget"] = (fte_jc["Budget_Salary"] / fte_jc["Budget_FTE"].replace(0, np.nan))
            fte_jc["Avg_Salary_Actual"] = (fte_jc["Actual_Salary"] / fte_jc["Actual_FTE"].replace(0, np.nan))
            fte_jc["JC_Name"] = fte_jc["Job Class"].apply(extract_name)
            fte_jc = fte_jc.sort_values("Budget_FTE", ascending=False)

            # Grouped bar: Budget FTE vs Actual FTE by Job Class
            top_jc = fte_jc[fte_jc["Budget_FTE"] > 0].head(15)
            if len(top_jc) > 0:
                fig_fte = go.Figure()
                fig_fte.add_trace(go.Bar(
                    name="Budget FTE", y=top_jc["JC_Name"], x=top_jc["Budget_FTE"],
                    orientation="h", marker_color="#245d62",
                    hovertemplate="%{y}<br>Budget: %{x:,.1f} FTE<extra></extra>"
                ))
                fig_fte.add_trace(go.Bar(
                    name="Actual FTE", y=top_jc["JC_Name"], x=top_jc["Actual_FTE"],
                    orientation="h", marker_color="#c64c43",
                    hovertemplate="%{y}<br>Actual: %{x:,.1f} FTE<extra></extra>"
                ))
                fig_fte.update_layout(
                    **plotly_layout(barmode="group", height=max(300, len(top_jc) * 32),
                    yaxis=dict(autorange="reversed", gridcolor="#e5e7eb"),
                    legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1)),
                )
                st.plotly_chart(fig_fte, width="stretch")

            # Detail table
            fte_display = fte_jc[["Job Class", "Budget_FTE", "Actual_FTE", "FTE_Variance",
                                "Avg_Salary_Budget", "Avg_Salary_Actual",
                                "Budget_Salary", "Actual_Salary"]].copy()
            fte_display.columns = ["Job Class", "Budget FTE", "Actual FTE", "FTE Variance",
                                "Avg Salary (Budget)", "Avg Salary (Actual)",
                                "Total Budget", "Total YTD"]
            st.dataframe(
                fte_display.style.format({
                    "Budget FTE": "{:,.2f}", "Actual FTE": "{:,.2f}", "FTE Variance": "{:+,.2f}",
                    "Avg Salary (Budget)": fmt_currency, "Avg Salary (Actual)": fmt_currency,
                    "Total Budget": fmt_currency, "Total YTD": fmt_currency
                }).map(
                    lambda v: "color: #c64c43" if isinstance(v, (int, float)) and v < -1
                    else ("color: #245d62" if isinstance(v, (int, float)) and v > 1 else ""),
                    subset=["FTE Variance"]
                ),
                width="stretch", height=min(500, len(fte_display) * 35 + 60)
            )

        # ── Staffing Balance: Function Category ──────────────────────────────
        st.markdown("---")
        st.markdown("#### Staffing Balance by Function")
        st.caption(
            "Compares FTE allocation across function categories. Watch for top-heavy "
            "administration relative to instruction and support."
        )

        if len(sal_fte_bud) > 0 or len(sal_fte_act) > 0:
            fb = sal_fte_bud.groupby("Func_Category", observed=True).agg(
                Budget_FTE=("Adjusted FTE", "sum"),
                Budget_Salary=("Adjusted Amt", "sum"),
            ).reset_index() if len(sal_fte_bud) > 0 else pd.DataFrame(columns=["Func_Category", "Budget_FTE", "Budget_Salary"])

            fa = sal_fte_act.groupby("Func_Category", observed=True).agg(
                Actual_FTE=("Actuals FTE", "sum"),
                Actual_Salary=("Actuals YTDAmount", "sum"),
            ).reset_index() if len(sal_fte_act) > 0 else pd.DataFrame(columns=["Func_Category", "Actual_FTE", "Actual_Salary"])

            fc = fillna_numeric(fb.merge(fa, on="Func_Category", how="outer"))
            fc_total_fte = fc["Actual_FTE"].sum()
            fc["Pct_of_FTE"] = (fc["Actual_FTE"] / fc_total_fte * 100) if fc_total_fte > 0 else 0
            fc = fc.sort_values("Budget_FTE", ascending=False)

            sc1, sc2 = st.columns([2, 3])

            with sc1:
                fig_staff = go.Figure(go.Pie(
                    labels=fc["Func_Category"], values=fc["Actual_FTE"],
                    hole=0.35, textinfo="label+percent", textposition="outside",
                    marker=dict(colors=["#245d62", "#c64c43", "#edc872", "#f4784e",
                                        "#1a474b", "#8fae5f", "#d4956a", "#5a9ea3",
                                        "#b85a3a", "#7a8c6e"][:len(fc)]),
                    hovertemplate="%{label}<br>FTE: %{value:,.1f}<br>%{percent}<extra></extra>"
                ))
                fig_staff.update_layout(**plotly_layout(height=400, showlegend=False,
                                        margin=dict(l=120, r=120, t=30, b=30)))
                st.plotly_chart(fig_staff, width="stretch")

            with sc2:
                fc_display = fc[["Func_Category", "Budget_FTE", "Actual_FTE",
                                "Pct_of_FTE", "Budget_Salary", "Actual_Salary"]].copy()
                fc_display.columns = ["Function Category", "Budget FTE", "Actual FTE",
                                    "% of Total FTE", "Salary Budget", "Salary YTD"]
                st.dataframe(fc_display.style.format({
                    "Budget FTE": "{:,.1f}", "Actual FTE": "{:,.1f}",
                    "% of Total FTE": "{:.1f}%",
                    "Salary Budget": fmt_currency, "Salary YTD": fmt_currency
                }), width="stretch", height=min(400, len(fc_display) * 35 + 60))

        # ── Contracted Services ──────────────────────────────────────────────
        st.markdown("---")
        st.markdown("#### Contracted Services (Object 53xxx)")
        st.caption("Contracted services do not carry FTE but represent significant expenditures.")

        con_act = sal_act[sal_act["Obj_Category"] == "Contracted Services"] if len(sal_act) > 0 else pd.DataFrame()
        con_bud = sal_bud[sal_bud["Obj_Category"] == "Contracted Services"] if len(sal_bud) > 0 else pd.DataFrame()

        if len(con_act) > 0 or len(con_bud) > 0:
            con_b = con_bud.groupby(["Function", "Object"], observed=True).agg(
                Budget=("Adjusted Amt", "sum")
            ).reset_index() if len(con_bud) > 0 else pd.DataFrame(columns=["Function", "Object", "Budget"])

            con_a = con_act.groupby(["Function", "Object"], observed=True).agg(
                YTD=("Actuals YTDAmount", "sum"), Enc=("Actuals Encumbrance", "sum")
            ).reset_index() if len(con_act) > 0 else pd.DataFrame(columns=["Function", "Object", "YTD", "Enc"])

            con_m = fillna_numeric(con_b.merge(con_a, on=["Function", "Object"], how="outer"))
            con_m["Available"] = con_m["Budget"] - con_m["YTD"] - con_m["Enc"]
            con_m["Pct_Used"] = ((con_m["YTD"] + con_m["Enc"]) / con_m["Budget"].replace(0, np.nan) * 100)
            con_m = con_m.sort_values("Budget", ascending=False)

            con_display = con_m[["Function", "Object", "Budget", "YTD", "Enc", "Available", "Pct_Used"]].copy()
            con_display.columns = ["Function", "Object", "Budget", "YTD Actuals",
                                "Encumbrance", "Available", "% Used"]
            st.dataframe(
                con_display.style.format({
                    "Budget": fmt_currency, "YTD Actuals": fmt_currency,
                    "Encumbrance": fmt_currency, "Available": fmt_currency,
                    "% Used": "{:.1f}%"
                }).map(
                    lambda v: "color: #c64c43; font-weight: 600" if isinstance(v, (int, float)) and v < 0 else "",
                    subset=["Available"]
                ),
                width="stretch", height=min(500, len(con_display) * 35 + 60)
            )
        else:
            st.info("No contracted services data available.")

    # Footer
    write_url_state()

    st.markdown("---")
    st.info(DISCLAIMER)

main()