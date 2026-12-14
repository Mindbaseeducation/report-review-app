"""
Complete, self-contained MPR Review System system in ONE file.

Inputs : Main file + Master Data file (.xlsx)
Output : One downloadable Excel  ->  "<Date> <N> cases.xlsx"

Pipeline (all in-process, no browser, no external apps):
  1. Master Academic Status lookup (Student ADEK Applicant ID; not found -> N/A)
  2. Abroad Mobile Number: restore numbers Excel turned into formulas
     (=1-617-212-1357 -> +1-617-212-1357), add missing "+", junk -> N/A
  3. Fill remaining blanks -> N/A
  4. Build "Student notes" = CONCAT of the 4 note columns
  5. Clean Data: list-like fields  ['a','b'] -> "a, b"   (from updated_excel.py)
  6. Batch split (50 for 100-200, 80 for >200) -- artifact/logging only
  7. Report Review: OpenAI gpt-5-mini, 10-rule prompt, parallel (from review.py)
  8. Merge -> reviewed dataset
  9. Grammar Check: Sensitive Word Flag + Incorrect Student Name Flag (from app.py)
 10. "Student Notes Character Count < 750" flag + final rename

SETUP
    pip install streamlit pandas openpyxl openai

"""

from __future__ import annotations

import ast
import concurrent.futures as cf
import datetime as dt
import io
import os
import re

import openai
import pandas as pd
import streamlit as st
from openpyxl import load_workbook

# ===========================================================================
# CONSTANTS
# ===========================================================================
NOTE_COLUMNS = [
    "Personal Well-Being Note",
    "Academic Performance Note",
    "Personal Development Note",
    "Other topics discussed",
]
MASTER_STATUS_COL = "Master Academic Status"
STUDENT_NOTES_COL = "Student notes"
CHARCOUNT_FLAG_COL = "Student Notes Character Count < 750"
ABROAD_MOBILE_COL = "Abroad Mobile Number"
REVIEW_STATUS_COL = "Approved / Disapproved / Need Clarification"
REVIEW_REMARK_COL = "HQ Remark"

# Fixed values (no longer exposed in the sidebar).
OPENAI_MODEL = "gpt-5-mini"
REVIEW_WORKERS = 16

DEFAULT_CLEAN_COLUMNS = [
    "Academic Concerns",
    "Student recognition",
    "Institution ECAs",
    "Non-Institution ECAs",
    "Location of Transfer"
]
SENSITIVE_WORDS = ["sex", "drugs", "alcohol", "aggression", "aggressive"]

_NA_TOKENS = {"", "-", "na", "n/a", "n/a.", "null", "none", "nan"}


# ===========================================================================
# HELPERS
# ===========================================================================
def _norm(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and pd.isna(value):
        return ""
    return str(value).strip()


def is_na_like(value) -> bool:
    return _norm(value).lower() in _NA_TOKENS


def _g(row, key):
    """Safe field access -> '' for missing/NaN."""
    try:
        v = row[key]
    except (KeyError, IndexError):
        return ""
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return ""
    return v


# ===========================================================================
# STAGE 1 -- master status, pathway clean, blanks, student notes
# ===========================================================================
def add_master_academic_status(main_df, master_df, key_column,
                               master_status_source_col=MASTER_STATUS_COL):
    if key_column not in main_df.columns:
        raise KeyError(f"Key column '{key_column}' not in main file.")
    if key_column not in master_df.columns:
        raise KeyError(f"Key column '{key_column}' not in master file.")
    if master_status_source_col not in master_df.columns:
        raise KeyError(f"'{master_status_source_col}' not in master file. "
                       f"Available: {list(master_df.columns)}")
    df = main_df.copy()
    master = master_df[[key_column, master_status_source_col]].copy()
    master["_k"] = master[key_column].map(_norm).str.lower()
    master = master.drop_duplicates(subset="_k", keep="first")
    lookup = dict(zip(master["_k"], master[master_status_source_col]))
    keys = df[key_column].map(_norm).str.lower()
    mapped = keys.map(lookup)
    matched = keys.isin(lookup.keys()) & keys.ne("")
    status = mapped.where(matched, other="N/A")
    status = status.map(lambda v: "N/A" if is_na_like(v) else v)
    df[MASTER_STATUS_COL] = status.values
    stats = {"total": len(df), "matched": int(matched.sum()),
             "not_found": int((~matched).sum())}
    return df, stats


# ===========================================================================
# ABROAD MOBILE NUMBER -- recover formula-mangled numbers + standardize
# ===========================================================================
# Power Automate writes "+1-617-212-1357" into SharePoint Excel, Excel turns
# the "+" into "=" and stores the formula "=1-617-212-1357", whose computed
# value (-2185) is what pandas reads. openpyxl with data_only=False returns
# the formula text itself, so the original digits can be recovered.

def _raw_to_str(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if pd.isna(v):
            return ""
        return str(int(v)) if v.is_integer() else str(v)
    return str(getattr(v, "text", v))  # ArrayFormula -> its formula text


def read_raw_column(file, column):
    """Return the raw cell contents (formula text, not computed values) of
    `column` on the first sheet, one entry per data row. None if unavailable."""
    try:
        if hasattr(file, "seek"):
            file.seek(0)
        wb = load_workbook(file, read_only=True, data_only=False)
        ws = wb.worksheets[0]
        rows = ws.iter_rows(values_only=True)
        header = next(rows, None)
        if not header:
            wb.close()
            return None
        names = [_norm(h) for h in header]
        if column not in names:
            wb.close()
            return None
        idx = names.index(column)
        values, empty = [], []
        for r in rows:
            values.append(r[idx] if idx < len(r) else None)
            empty.append(all(c is None or _norm(c) == "" for c in r))
        wb.close()
        while empty and empty[-1]:  # pandas drops trailing empty rows too
            empty.pop()
            values.pop()
        return [_raw_to_str(v) for v in values]
    except Exception:
        return None
    finally:
        if hasattr(file, "seek"):
            file.seek(0)


def restore_raw_column(file, df, column=ABROAD_MOBILE_COL, log=print):
    """Replace `column` in df with the raw cell text from the uploaded file."""
    if column not in df.columns:
        return df
    raw = read_raw_column(file, column)
    if raw is None or len(raw) != len(df):
        log(f"  warning: could not read raw '{column}' cells; using computed values")
        return df
    df = df.copy()
    df[column] = raw
    return df


_PHONE_NA_WORDS = {"not applicable", "not available", "nil", "no", "no number",
                   "none", "na.", "n.a", "n.a.", "not provided", "unknown", "0"}


def standardize_phone(value) -> str:
    """'=1-617-212-1357' / '-1-617-...' / '1-617-...' -> '+1-617-...'.
    Blank, NA-like, text, or too-short/too-long values -> 'N/A'."""
    s = _norm(value).lstrip("'").strip()
    if is_na_like(s) or s.lower() in _PHONE_NA_WORDS:
        return "N/A"
    body = s.lstrip("+=-").strip()           # '=' / '-' / '+' all mean '+'
    body = body.lstrip("+=-").strip()        # handles '+ =1...', '= +1...'
    if re.fullmatch(r"\d+\.0", body):        # numeric cell read as '16172121357.0'
        body = body[:-2]
    if body.startswith("00"):                # international prefix 00 == +
        body = body[2:].lstrip()
    if not re.fullmatch(r"[\d\s\-().]+", body):
        return "N/A"                          # contains letters / other junk
    digits = re.sub(r"\D", "", body)
    if not 7 <= len(digits) <= 15:            # e.g. -2185 (already computed) -> junk
        return "N/A"
    if digits.startswith("0"):                # local format; country code unknown
        return body
    return "+" + body


def standardize_abroad_mobile(df, column=ABROAD_MOBILE_COL):
    if column not in df.columns:
        return df, None
    df = df.copy()
    before = df[column].map(_norm)
    df[column] = before.map(standardize_phone)
    stats = {
        "restored_from_formula": int(before.str.startswith("=").sum()),
        "set_to_na": int((df[column] == "N/A").sum()),
        "total": len(df),
    }
    return df, stats


def build_student_notes(df, note_columns=NOTE_COLUMNS):
    df = df.copy()
    note_columns = list(note_columns)
    present = [c for c in note_columns if c in df.columns]
    missing = [c for c in note_columns if c not in df.columns]
    for c in present:
        df[c] = df[c].map(lambda v: "" if is_na_like(v) else str(v).strip())

    def _concat(row):
        return " ".join(str(row[c]) if c in present else "" for c in note_columns)

    df[STUDENT_NOTES_COL] = df.apply(_concat, axis=1)
    return df, missing


def fill_blanks_with_na(df, exclude=()):
    df = df.copy()
    exclude = set(exclude)
    for c in df.columns:
        if c in exclude:
            continue
        df[c] = df[c].map(lambda v: "N/A" if is_na_like(v) else v)
    return df


# ===========================================================================
# CLEAN DATA  (port of updated_excel.py)
# ===========================================================================
def _clean_cell(cell):
    try:
        parsed = ast.literal_eval(cell)
        if isinstance(parsed, list):
            return ", ".join(str(x) for x in parsed)
        return str(parsed)
    except Exception:
        return cell


def clean_data(df, columns=None):
    df = df.copy()
    cols = columns if columns is not None else DEFAULT_CLEAN_COLUMNS
    for col in cols:
        if col in df.columns:
            df[col] = df[col].astype(str).apply(_clean_cell)
    return df


# ===========================================================================
# BATCH SPLIT
# ===========================================================================
def batch_size_for(n):
    if n > 200:
        return 80
    if 100 <= n <= 200:
        return 50
    return None


def split_into_batches(df):
    n = len(df)
    size = batch_size_for(n)
    if size is None:
        return [df.copy()]
    return [df.iloc[i:i + size].copy() for i in range(0, n, size)]


# ===========================================================================
# REPORT REVIEW  (port of review.py)
# ===========================================================================
def generate_prompt(row):
    return f"""
You are an expert academic reviewer.

Below is a student's monthly report:

--- STUDENT DATA ---

📘 Study Status:
- Khotwa Program Status: {_g(row,'Khotwa Program Status')}
- Reason for student not taking classes: {_g(row,'Reason for student not taking classes')}
- Reason why student may not return: {_g(row,'Reason why student may not return')}
- Master Academic Status: {_g(row,'Master Academic Status')}
- Current Academic Status: {_g(row,'Current Academic Status')}
- Flag for 1:1 mentoring session: {_g(row,'Did Mentoring Session take place?')}
- Date of meeting with student: {_g(row,'Date of meeting with student')}
- High Priority Flagging: {_g(row,'High Priority Flagging')}
- UAE Mobile Number: {_g(row,'UAE Mobile Number')}
- Abroad Mobile Number: {_g(row,'Abroad Mobile Number')}

📘 Academic:
- Academic Concerns: {_g(row,'Academic Concerns')}
- Is Student engaged with Improvement plan: {_g(row,'Is Student engaged with Improvement plan')}
- Update on current grades: {_g(row,'Update on current grades')}

🗣️ Student Interaction:
- Notes Submission Feasibility: {_g(row,'Notes Submission Feasibility')}
- Student Engagement Outreach Details: {_g(row,'Student Engagement Outreach Details')}

🎯 Address:
- Accommodation Type: {_g(row,'Accommodation Type')}
- Address Line 1: {_g(row,'Address Line 1')}
- Address Line 2: {_g(row,'Address Line 2')}
- Address City: {_g(row,'Address City')}
- Address State: {_g(row,'Address State')}

📝 Notes on student:
{_norm(_g(row,'Student notes')) or 'N/A'}

---

🔍 PRIMARY REVIEW OBJECTIVE:

You must interpret the “Notes on student” to verify the logical correctness of:
- "Academic Concerns"
- "Khotwa Program Status"
- "Update on current grades"
- All other key fields

Each rule below is **mandatory**. If any one rule is violated, you must:
- Set **Status = Need Clarification**
- Mention the rule number and reason in **Remark**

---

📜 LOGICAL RULES TO VALIDATE (ALL ARE EQUALLY IMPORTANT):

🔹 Rule 1: Academic Concerns
The valid "Academic Concerns" values are:
- Student "At Risk" Below 2.5CGPA / 55%
- Difficulty understanding course content
- Health issues affecting academic performance
- Poor class attendance (in-person or online)
- Consistent borderline grades
- Missed assignment or coursework deadlines
- Enrolling in courses not counting toward degree
- Withdrew /dropped class without ADEK approval
- Failing course(s)
- Academic warning / probation from institution
- Misusing Pass / Fail options to protect GPA
- Immigration / visa issues impacting academic standing / progress
- Missed university application deadline due to student inaction
- Missed university application deadline due to ADEK approval
- Missed deadline for transfer due to student inaction
- Tested out of ESL but English proficiency is poor
- Academic Integrity Violation
- Financial Hold impacting enrolment

- If "Academic Concerns" contains any of the values above, then for EACH selected concern, "Notes on student" must **justify** the concern and **describe** the action taken to address it
Vice versa: If "Notes on student" clearly describe a situation that matches one of the concerns listed above, then that matching concern must be present in "Academic Concerns"
- Be lenient: minor, routine or one-off academic remarks (e.g. finding a topic slightly challenging, a single low quiz score, busy exam period, general study tips discussed) are NOT academic concerns and must NOT trigger this rule. Only flag when the notes clearly describe an ongoing issue that matches a concern from the list above
- If "Academic Concerns" is "No concerns" or "N/A" and the notes only mention minor issues, this rule is NOT violated

🔹 Rule 2: Address Check  
- If "Accommodation Type" is "Homestay" or "College Dormitory / Student Residential Community" or "Private Accommodation" or "Temporary Accommodation - Friends / Family" or "Temporary Accommodation - Hotel / Airbnb", then none of "Address Line 1", "Address Line 2", "Address City", or "Address State" should be "N/A"
- If "Khotwa Program Status" = "Scholarship Active - Currently taking classes", then "Accommodation Type" must not be Student in pathway transition nor Student under withdrawal
Vice Versa: If "Accommodation Type" is Student in pathway transition or Student under withdrawal, then "Khotwa Program Status" must not be "Scholarship Active - Currently taking classes"

🔹 Rule 3: Date of meeting with student Check
If "Flag for 1:1 mentoring session" = "Yes", then "Date of meeting with student" must:
- Not be a future date; and
- Not be earlier than the 25th of the previous month relative to the current date

🔹 Rule 4: Academic Hierarchy Check
Ensure that academic status progression follows this strict hierarchy: "English Program Courses Only" or "Foundation Courses" → "Hybrid / Bridge" → "Associate Degree Courses Only" or "Diploma" → "Bachelor Degree Courses Only"
The transition from "Master Academic Status" to "Current Academic Status" must always move forward or remain at the same level within this hierarchy

🔹 Rule 5: Additional Notes-Based Validations  
- If "Is Student engaged with Improvement plan" = "No", then "Notes on student" must **justify** why the student is not engaged with the improvement plan and include a description of the action taken to address the situation
- If "Update on current grades" is "At risk of falling below 2.5CGPA / 55% WAM", "Not on track to pass English level", or "Tracking below 2.5CGPA / 55% WAM", then "Notes on student" must **justify** the selected update and include a description of the action taken to address the situation
- If the "Notes on student" contain any negative statement, allegation, complaint, criticism, or adverse remark about Mindbase, its staff, processes, services, or organization, classify the case as "Need Clarification" to ensure the remark is reviewed for accuracy and context before acceptance

🔹 Rule 6: Abroad Mobile Number Check
- If "Khotwa Program Status" = "Scholarship Active - Currently taking classes", then "Abroad Mobile Number" must NOT start with "+971" (a UAE number cannot be the abroad number of a student currently studying abroad)
- "Abroad Mobile Number" = "N/A" does not violate this rule

🔹 Rule 7: Student Interaction Check
- If "Notes Submission Feasibility" = "No - please describe outreach attempts in next question", then BOTH of the following must hold:
  (a) "Notes on student" must be "N/A"; and
  (b) "Student Engagement Outreach Details" must NOT be "N/A" and must describe the outreach attempts made and the reason why notes could not be submitted
- If "Notes Submission Feasibility" = "Yes", then "Notes on student" must NOT be "N/A"
- "Notes Submission Feasibility" = "N/A" does not violate this rule
- If "Notes Submission Feasibility" = "No - please describe outreach attempts in next question", do not apply the notes-justification requirements of Rule 1 and Rule 5

---

If multiple rules are violated, list all.
Return the result **strictly** in the following format — do not add any explanation or extra commentary:

Status: [Approved / Need Clarification]  
Remark: List *all violated rules* together in the following format:
        Rule A violated: explanation; Rule B violated: explanation; Rule C violated: explanation; Rule D violated: explanation

"""


def extract_field(lines, label):
    for line in lines:
        m = re.match(rf"^{label}\s*:\s*(.*)", line.strip(), re.IGNORECASE)
        if m:
            return m.group(1).strip()
    return ""


def review_student(row):
    prompt = generate_prompt(row)
    try:
        response = openai.ChatCompletion.create(
            model="gpt-6.2-sol",
            messages=[
                {"role": "system", "content": "You are a strict academic reviewer applying all rules equally."},
                {"role": "user", "content": prompt}
            ]
        )
        content = response['choices'][0]['message']['content']
        lines = content.strip().split("\n")
        status = extract_field(lines, "Status")
        remark = extract_field(lines, "Remark") if status.lower() != "approved" else ""
        return status, remark
    except Exception as e:
        return "Error", str(e)


def review_dataframe(df, api_key=None, model="gpt-5-mini", max_workers=REVIEW_WORKERS, progress=None):
    df = df.copy()
    if api_key:
        openai.api_key = api_key
    n = len(df)
    rows = list(df.iterrows())
    results = {}

    def _worker(item):
        i, (_, row) = item
        return i, review_student(row)

    done = 0
    with cf.ThreadPoolExecutor(max_workers=max_workers) as ex:
        for i, res in ex.map(_worker, enumerate(rows)):
            results[i] = res
            done += 1
            if progress:
                progress(done, n)
    df[REVIEW_STATUS_COL] = [results[i][0] for i in range(n)]
    df[REVIEW_REMARK_COL] = [results[i][1] for i in range(n)]
    return df


# ===========================================================================
# GRAMMAR CHECK  (port of app.py; contact check removed per request)
# ===========================================================================
def _detect_sensitive_words(note):
    note = "" if note is None else str(note)
    found = [w for w in SENSITIVE_WORDS
             if re.search(rf"\b{re.escape(w)}\b", note, re.IGNORECASE)]
    return f"Yes: {', '.join(found)}" if found else "No"


def _check_student_name(row):
    note = str(_g(row, "Student notes")).lower()
    name_val = _g(row, "Student Name")
    first = str(name_val).split()[0].lower() if str(name_val).strip() else ""
    if (first and first in note) or ("student" in note) or ("mentee" in note):
        return "No"
    return "Yes"


def grammar_check(df):
    df = df.copy()
    notes = df["Student notes"] if "Student notes" in df.columns else pd.Series([""] * len(df))
    df["Sensitive Word Flag"] = notes.apply(_detect_sensitive_words)
    df["Incorrect Student Name Flag"] = df.apply(_check_student_name, axis=1)
    return df


# ===========================================================================
# CHARACTER-COUNT FLAG + FILENAME
# ===========================================================================
def char_count(text):
    s = "" if text is None else str(text)
    s = re.sub(r"\s+", " ", s).strip()
    return len(s)


def add_charcount_flag(df, notes_col=STUDENT_NOTES_COL, threshold=750):
    df = df.copy()
    if notes_col not in df.columns:
        raise KeyError(f"'{notes_col}' column required for character-count flag.")
    df[CHARCOUNT_FLAG_COL] = df[notes_col].map(
        lambda v: "Yes" if char_count(v) < threshold else "No")
    return df


def _ordinal(day):
    if 11 <= day % 100 <= 13:
        suf = "th"
    else:
        suf = {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{day}{suf}"


def final_report_name(n_cases, when=None):
    when = when or dt.date.today()
    return f"{_ordinal(when.day)} {when.strftime('%B')} {n_cases} cases.xlsx"


def df_to_xlsx_bytes(df):
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Sheet1")
    return buf.getvalue()


# ===========================================================================
# PIPELINE
# ===========================================================================
def run_pipeline(main_df, master_df, *, match_key="Student ADEK Applicant ID", report_date=None,
                 api_key=None, model=OPENAI_MODEL, review_workers=REVIEW_WORKERS,
                 clean_columns=None, log=print):
    report_date = report_date or dt.date.today()

    log("Stage 1: master status + pathway clean + blanks->N/A + student notes")
    df, stats = add_master_academic_status(main_df, master_df, match_key)
    log(f"  matched={stats['matched']}  not_found(N/A)={stats['not_found']}  total={stats['total']}")
    df, phone_stats = standardize_abroad_mobile(df)
    if phone_stats:
        log(f"  Abroad Mobile Number: restored_from_formula={phone_stats['restored_from_formula']}  "
            f"set_to_N/A={phone_stats['set_to_na']}")
    df, missing = build_student_notes(df)
    if missing:
        log(f"  note columns missing (skipped): {missing}")
    df = fill_blanks_with_na(df, exclude=[STUDENT_NOTES_COL])

    log("Step: Clean Data (list-field cleaning)")
    df = clean_data(df, columns=clean_columns)

    batches = split_into_batches(df)
    size = batch_size_for(len(df))
    log(f"Step: batch split -> {len(batches)} batch(es) "
        f"(size {size if size else 'single (<100)'})")

    if not api_key:
        raise RuntimeError("Report Review needs an OpenAI API key. Enter it in the "
                           "sidebar or set OPENAI_API_KEY.")
    log(f"Step: AI Report Review via {model} ({review_workers} workers)")

    def _prog(done, total):
        if done == total or done % 25 == 0:
            log(f"  reviewed {done}/{total}")

    df = review_dataframe(df, api_key=api_key, model=model,
                          max_workers=review_workers, progress=_prog)

    log("Step: Grammar check (sensitive words + name)")
    df = grammar_check(df)

    notes_col = next((c for c in df.columns if "student notes" in c.lower()),
                     STUDENT_NOTES_COL)
    df = add_charcount_flag(df, notes_col=notes_col)
    flagged = int((df[CHARCOUNT_FLAG_COL] == "Yes").sum())
    fname = final_report_name(len(df), report_date)
    log(f"Step: char-count flag (flagged<750={flagged})  ->  {fname}")
    return df, fname, stats


# ===========================================================================
# STREAMLIT UI
# ===========================================================================
def main():
    st.set_page_config(page_title="MPR Review System", page_icon="📋", layout="wide")
    st.title("📋 MPR Review System")
    st.caption("Upload the Main file and the Master Data file. Everything runs "
               "in-process and produces one final Excel to download.")

    c1, c2 = st.columns(2)
    main_file = c1.file_uploader("Main file (.xlsx)", type=["xlsx", "xls"])
    master_file = c2.file_uploader("Master Data file (.xlsx)", type=["xlsx", "xls"])

    with st.sidebar:
        st.header("Settings")
        match_key = st.text_input("Match key column", value="Student ADEK Applicant ID")
        report_date = st.date_input("Report date", value=dt.date.today())

    # OpenAI key comes from Streamlit secrets:
    #   .streamlit/secrets.toml ->  [openai]
    #                                api_key = "sk-..."
    try:
        api_key = st.secrets["openai"]["api_key"]
        openai.api_key = api_key
    except Exception:
        api_key = os.environ.get("OPENAI_API_KEY")
        if api_key:
            openai.api_key = api_key
        else:
            st.sidebar.warning(
                "No OpenAI key found. Add it to .streamlit/secrets.toml under "
                "[openai] api_key = \"sk-...\" (or set OPENAI_API_KEY).")

    ready = bool(main_file and master_file)
    if st.button("🚀 Run", type="primary", disabled=not ready):
        try:
            main_df = pd.read_excel(main_file, dtype=str)
            master_df = pd.read_excel(master_file, dtype=str)
        except Exception as e:
            st.error(f"Could not read input files: {e}")
            return

        log_box = st.empty()
        logs = []
        def log(msg):
            logs.append(str(msg)); log_box.code("\n".join(logs))

        # Recover Abroad Mobile Numbers that Excel stored as formulas.
        main_df = restore_raw_column(main_file, main_df, ABROAD_MOBILE_COL, log=log)

        with st.status("Running pipeline…", expanded=True):
            try:
                result_df, fname, stats = run_pipeline(
                    main_df, master_df, match_key=match_key, report_date=report_date,
                    api_key=api_key or None, model=OPENAI_MODEL,
                    review_workers=REVIEW_WORKERS, log=log)
            except Exception as e:
                st.error(f"Pipeline failed: {e}")
                return

        st.success(f"Done — {len(result_df)} students processed → {fname}")
        m1, m2, m3 = st.columns(3)
        m1.metric("Total", stats["total"])
        m2.metric("Matched in master", stats["matched"])
        m3.metric("Set to N/A", stats["not_found"])
        st.dataframe(result_df.head(20), use_container_width=True)
        st.download_button(
            "⬇️ Download final Excel", data=df_to_xlsx_bytes(result_df),
            file_name=fname,
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


if __name__ == "__main__":
    main()
