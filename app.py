import hashlib
import hmac
import random
import re
import time
from datetime import datetime

import gspread
import pandas as pd
import streamlit as st
from openai import OpenAI
from streamlit_gsheets import GSheetsConnection

# --- 1. PAGE SETUP ---
st.set_page_config(page_title="HKU Physics Quiz", page_icon="⚛️", layout="wide")

LOG_HEADERS = [
    "timestamp",
    "student_id",
    "student_year",
    "bank_name",
    "question_id",
    "correct_answer",
    "student_choice",
    "is_correct",
    "time_sec",
    "difficulty_rating",
    "pilot_notes",
]

SESSION_HEADERS = [
    "student_id",
    "bank_name",
    "student_year",
    "start_epoch",
    "question_order",
]

# --- 2. INITIALIZE CONNECTIONS ---
conn = st.connection("gsheets", type=GSheetsConnection)
SPREADSHEET_ID = st.secrets["SPREADSHEET_ID"]

client = OpenAI(
    base_url="https://openrouter.ai/api/v1",
    api_key=st.secrets["OPENROUTER_API_KEY"],
)


# --- 3. HELPER FUNCTIONS ---
@st.cache_resource
def get_gspread_spreadsheet():
    """Return an authenticated gspread Spreadsheet handle for atomic writes."""
    creds_dict = dict(st.secrets["connections"]["gsheets"])
    gc = gspread.service_account_from_dict(creds_dict)
    if str(SPREADSHEET_ID).startswith("http"):
        return gc.open_by_url(SPREADSHEET_ID)
    return gc.open_by_key(SPREADSHEET_ID)


@st.cache_resource
def get_worksheet_with_headers(tab_name: str, headers: tuple[str, ...]):
    """Ensure a worksheet exists with headers once per server session."""
    sh = get_gspread_spreadsheet()
    try:
        ws = sh.worksheet(tab_name)
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=tab_name, rows=1000, cols=len(headers))
        ws.append_row(list(headers), value_input_option="USER_ENTERED")
        return ws

    if not ws.row_values(1):
        ws.append_row(list(headers), value_input_option="USER_ENTERED")
    return ws


def append_response_row(row_dict: dict):
    """Atomically append one student response without overwriting concurrent submissions."""
    ws = get_worksheet_with_headers("Responses_Log", tuple(LOG_HEADERS))
    row_values = [row_dict.get(col, "") for col in LOG_HEADERS]
    ws.append_row(row_values, value_input_option="USER_ENTERED")


def append_session_row(row_dict: dict):
    """Atomically register a new student quiz session so refreshes preserve timer and order."""
    ws = get_worksheet_with_headers("Active_Sessions", tuple(SESSION_HEADERS))
    row_values = [row_dict.get(col, "") for col in SESSION_HEADERS]
    ws.append_row(row_values, value_input_option="USER_ENTERED")


def upsert_worksheet_df(tab_name: str, data_df: pd.DataFrame, allow_overwrite: bool = True) -> bool:
    """Create a worksheet if missing, or replace its contents if allow_overwrite is True."""
    sh = get_gspread_spreadsheet()
    clean_df = data_df.fillna("").astype(str)
    rows = [clean_df.columns.tolist()] + clean_df.values.tolist()

    try:
        ws = sh.worksheet(tab_name)
        if not allow_overwrite:
            return False
        ws.clear()
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(
            title=tab_name,
            rows=max(len(rows) + 10, 100),
            cols=max(len(clean_df.columns) + 2, 10),
        )

    ws.update(range_name="A1", values=rows, value_input_option="USER_ENTERED")
    return True


def fetch_student_progress(student_id: str, bank_name: str) -> tuple[dict | None, dict[str, int]]:
    """Load an existing session record and map of already-logged {question_id: is_correct}."""
    target_sid = student_id.strip().lower()
    target_bank = str(bank_name).strip()

    session_record = None
    sessions_ws = get_worksheet_with_headers("Active_Sessions", tuple(SESSION_HEADERS))
    for rec in sessions_ws.get_all_records():
        if (
            str(rec.get("student_id", "")).strip().lower() == target_sid
            and str(rec.get("bank_name", "")).strip() == target_bank
        ):
            session_record = rec

    answered_map: dict[str, int] = {}
    log_ws = get_worksheet_with_headers("Responses_Log", tuple(LOG_HEADERS))
    for rec in log_ws.get_all_records():
        if (
            str(rec.get("student_id", "")).strip().lower() == target_sid
            and str(rec.get("bank_name", "")).strip() == target_bank
        ):
            qid = str(rec.get("question_id", "")).strip()
            if qid and qid not in answered_map:
                is_corr_val = str(rec.get("is_correct", "0")).strip().upper()
                answered_map[qid] = 1 if is_corr_val in {"1", "1.0", "TRUE"} else 0

    return session_record, answered_map


def delete_student_records(student_id: str, bank_name: str, clear_responses: bool = False) -> tuple[int, int]:
    """Delete matching rows bottom-to-top so concurrent appends at the bottom remain intact."""
    target_sid = student_id.strip().lower()
    target_bank = str(bank_name).strip()
    removed_sessions = 0
    removed_logs = 0

    def _delete_matching(ws):
        all_rows = ws.get_all_values()
        if len(all_rows) <= 1:
            return 0
        headers = [h.strip() for h in all_rows[0]]
        if "student_id" not in headers or "bank_name" not in headers:
            return 0
        sid_col = headers.index("student_id")
        bank_col = headers.index("bank_name")

        rows_to_delete = [
            row_idx
            for row_idx, row in enumerate(all_rows[1:], start=2)
            if len(row) > max(sid_col, bank_col)
            and row[sid_col].strip().lower() == target_sid
            and row[bank_col].strip() == target_bank
        ]
        for row_idx in reversed(rows_to_delete):
            ws.delete_rows(row_idx)
        return len(rows_to_delete)

    sessions_ws = get_worksheet_with_headers("Active_Sessions", tuple(SESSION_HEADERS))
    removed_sessions = _delete_matching(sessions_ws)

    if clear_responses:
        log_ws = get_worksheet_with_headers("Responses_Log", tuple(LOG_HEADERS))
        removed_logs = _delete_matching(log_ws)

    return removed_sessions, removed_logs


def build_deterministic_order(
    question_ids: list[str], student_id: str, bank_name: str, shuffle: bool, limit: int
) -> list[str]:
    """Generate a reproducible per-student question order."""
    ordered = list(question_ids)
    if shuffle:
        seed_hex = hashlib.sha256(
            f"{student_id.strip().lower()}::{str(bank_name).strip()}".encode("utf-8")
        ).hexdigest()
        rng = random.Random(int(seed_hex, 16))
        rng.shuffle(ordered)
    return ordered[:limit]


def find_next_unanswered_index(questions: list[dict], answered_ids: set[str], start_at: int = 0) -> int:
    """Return the index of the next unanswered question, or len(questions) if all done."""
    for idx in range(start_at, len(questions)):
        qid = str(questions[idx].get("question_id", f"Q{idx + 1}")).strip()
        if qid not in answered_ids:
            return idx
    return len(questions)


def start_or_resume_session(
    student_id: str,
    student_year: str,
    bank_df: pd.DataFrame,
    bank_name: str,
    max_q: int,
    shuffle: bool,
    limit_mins: int,
):
    """Initialize a new quiz session or restore an existing one from Google Sheets."""
    clean_sid = student_id.strip()
    clean_bank = str(bank_name).strip()

    q_records = bank_df.to_dict(orient="records")
    q_map = {str(r["question_id"]).strip(): r for r in q_records}
    all_qids = list(q_map.keys())
    planned_total = min(max_q, len(all_qids))

    session_record, answered_map = fetch_student_progress(clean_sid, clean_bank)
    now = time.time()

    if session_record:
        saved_order = [
            qid.strip()
            for qid in str(session_record.get("question_order", "")).split(" | ")
            if qid.strip() in q_map
        ]
        if not saved_order:
            saved_order = build_deterministic_order(
                all_qids, clean_sid, clean_bank, shuffle, planned_total
            )
        try:
            quiz_start_time = float(session_record.get("start_epoch", now))
        except (TypeError, ValueError):
            quiz_start_time = now
        restored_year = str(session_record.get("student_year", "")).strip() or student_year
        resumed = True
    else:
        saved_order = build_deterministic_order(
            all_qids, clean_sid, clean_bank, shuffle, planned_total
        )
        quiz_start_time = now
        restored_year = student_year
        resumed = len(answered_map) > 0
        append_session_row(
            {
                "student_id": clean_sid,
                "bank_name": clean_bank,
                "student_year": restored_year,
                "start_epoch": round(quiz_start_time, 2),
                "question_order": " | ".join(saved_order),
            }
        )

    session_questions = [q_map[qid] for qid in saved_order]
    session_qid_set = set(saved_order)
    answered_in_session = {
        qid: score for qid, score in answered_map.items() if qid in session_qid_set
    }
    answered_ids = set(answered_in_session.keys())
    next_q_idx = find_next_unanswered_index(session_questions, answered_ids, start_at=0)
    time_expired = (now - quiz_start_time) >= (limit_mins * 60)

    st.session_state.update(
        {
            "student_id": clean_sid,
            "student_year": restored_year,
            "quiz_questions": session_questions,
            "answered_ids": answered_ids,
            "current_q": next_q_idx,
            "score": sum(answered_in_session.values()),
            "quiz_started": True,
            "quiz_start_time": quiz_start_time,
            "time_expired": time_expired,
            "submitted": False,
            "q_start_time": now,
            "time_sec": 0.0,
            "student_choice": None,
            "is_correct": False,
            "ai_hint": None,
            "resume_notice": (
                f"Resumed session for **{clean_sid}** "
                f"({len(answered_ids)}/{len(session_questions)} questions already logged)."
                if resumed
                else None
            ),
        }
    )

    st.query_params["sid"] = clean_sid
    st.query_params["bank"] = clean_bank


def check_admin_credentials(username: str, password: str) -> bool:
    """Validate admin credentials against st.secrets using constant-time comparison."""
    expected_user = st.secrets.get("ADMIN_USER", "")
    expected_pass = st.secrets.get("ADMIN_PASS", "")
    if not expected_user or not expected_pass:
        return False
    return hmac.compare_digest(username.strip(), str(expected_user)) and hmac.compare_digest(
        password, str(expected_pass)
    )


def normalize_latex(text, inline_only: bool = False) -> str:
    """Convert standard LaTeX delimiters to Streamlit-compatible Markdown/KaTeX syntax."""
    if pd.isna(text):
        return ""
    s = str(text).strip()

    s = re.sub(
        r"\\\[(.*?)\\\]",
        lambda m: f"${m.group(1).strip()}$"
        if inline_only
        else f"\n\n$$\n{m.group(1).strip()}\n$$\n\n",
        s,
        flags=re.DOTALL,
    )
    s = re.sub(r"\\\((.*?)\\\)", lambda m: f"${m.group(1).strip()}$", s, flags=re.DOTALL)

    if inline_only:
        s = re.sub(r"\$\$(.*?)\$\$", lambda m: f"${m.group(1).strip()}$", s, flags=re.DOTALL)
        s = re.sub(r"\s*\n\s*", " ", s)
    else:
        s = re.sub(
            r"\$\$(.*?)\$\$",
            lambda m: f"\n\n$$\n{m.group(1).strip()}\n$$\n\n",
            s,
            flags=re.DOTALL,
        )
        s = re.sub(r"\n{3,}", "\n\n", s).strip()

    return s


def parse_options(raw_opt_string) -> list[str]:
    """Split answer choices using ' | ' (preferred for LaTeX) with comma fallback."""
    raw = "" if pd.isna(raw_opt_string) else str(raw_opt_string)
    parts = raw.split(" | ") if " | " in raw else raw.split(",")
    return [opt.strip() for opt in parts if opt.strip()]


@st.fragment(run_every="1s")
def render_countdown_timer(start_time: float, limit_mins: int):
    """Ticking countdown timer that ends the quiz when time reaches zero."""
    elapsed = time.time() - start_time
    remaining = int(limit_mins * 60 - elapsed)

    if remaining <= 0:
        st.session_state.time_expired = True
        st.rerun(scope="app")

    mins, secs = divmod(remaining, 60)
    if remaining <= 60:
        st.error(f"⏳ **Time Remaining: {mins:02d}:{secs:02d}**")
    elif remaining <= 300:
        st.warning(f"⏳ **Time Remaining: {mins:02d}:{secs:02d}**")
    else:
        st.info(f"⏳ **Time Remaining: {mins:02d}:{secs:02d}**")


# --- 4. FETCH TEACHER SETTINGS ---
time_limit_mins = 30
active_bank = 0  # Fallback to first tab if Settings tab is missing
max_questions = 80
shuffle_questions = True

try:
    settings_df = conn.read(spreadsheet=SPREADSHEET_ID, worksheet="Settings", ttl=10)
    if not settings_df.empty and {"Setting", "Value"}.issubset(settings_df.columns):
        settings_map = dict(
            zip(settings_df["Setting"].astype(str).str.strip(), settings_df["Value"])
        )
        if "Time Limit" in settings_map and pd.notna(settings_map["Time Limit"]):
            time_limit_mins = int(float(settings_map["Time Limit"]))
        if "Active Bank" in settings_map and pd.notna(settings_map["Active Bank"]):
            active_bank = str(settings_map["Active Bank"]).strip()
        if "Max Questions" in settings_map and pd.notna(settings_map["Max Questions"]):
            max_questions = int(float(settings_map["Max Questions"]))
        if "Shuffle Questions" in settings_map and pd.notna(settings_map["Shuffle Questions"]):
            shuffle_questions = str(settings_map["Shuffle Questions"]).strip().upper() in {
                "TRUE",
                "1",
                "YES",
            }
except Exception:
    pass

# --- 5. LOAD THE ACTIVE QUESTION BANK ---
try:
    df = conn.read(spreadsheet=SPREADSHEET_ID, worksheet=active_bank, ttl=30)
    df.columns = df.columns.str.strip()
    df = df.dropna(subset=["question_id"]).reset_index(drop=True)
except Exception:
    st.error(
        f"🚨 **DATABASE ERROR:** Cannot load worksheet '{active_bank}'. Check the tab name in Google Sheets."
    )
    st.stop()

# --- 6. SIDEBAR & APP ROUTING ---
st.title("⚛️ HKU Physics Question Bank")

with st.sidebar:
    st.write("### Teacher Portal")
    admin_user = st.text_input("Name:")
    admin_pass = st.text_input("ID:", type="password")
    is_admin = check_admin_credentials(admin_user, admin_pass)

if is_admin:
    # ==========================================
    #              ADMIN DASHBOARD
    # ==========================================
    st.success("✅ Logged in as Administrator")
    tab1, tab2, tab3 = st.tabs(["📊 Analytics & Calibration", "⚙️ Quiz Settings", "📁 Bulk Upload"])

    with tab1:
        st.write("### Live Student Responses (`Responses_Log`)")
        try:
            log_df = conn.read(spreadsheet=SPREADSHEET_ID, worksheet="Responses_Log", ttl=0)
            log_df = log_df.dropna(how="all")
            st.dataframe(log_df, use_container_width=True)

            if not log_df.empty and "question_id" in log_df.columns:
                st.write("### 📈 Question Difficulty Summary (Post-Treatment Preview)")
                log_df["is_correct_num"] = (
                    log_df["is_correct"]
                    .astype(str)
                    .str.upper()
                    .map({"TRUE": 1, "1": 1, "1.0": 1})
                    .fillna(0)
                )
                log_df["time_sec"] = pd.to_numeric(log_df["time_sec"], errors="coerce")
                log_df["difficulty_rating"] = pd.to_numeric(
                    log_df["difficulty_rating"], errors="coerce"
                )

                summary = (
                    log_df.groupby("question_id")
                    .agg(
                        Attempts=("student_id", "count"),
                        Pass_Rate=("is_correct_num", "mean"),
                        Mean_Time_s=("time_sec", "mean"),
                        Mean_Rating_1_to_3=("difficulty_rating", "mean"),
                    )
                    .reset_index()
                )
                summary["Pass_Rate"] = (summary["Pass_Rate"] * 100).round(1).astype(str) + "%"
                summary["Mean_Time_s"] = summary["Mean_Time_s"].round(1)
                summary["Mean_Rating_1_to_3"] = summary["Mean_Rating_1_to_3"].round(2)
                st.dataframe(summary, use_container_width=True)
        except Exception as e:
            st.warning(f"No responses logged yet, or 'Responses_Log' tab is missing. ({e})")

        st.write("---")
        st.write("### Active Question Database")
        st.dataframe(df, use_container_width=True)

        if not df.empty:
            with st.expander("🔍 Preview LaTeX Rendering (Active Bank)"):
                preview_ids = df["question_id"].astype(str).tolist()
                selected_id = st.selectbox("Select Question ID to inspect:", preview_ids)
                preview_row = df[df["question_id"].astype(str) == selected_id].iloc[0]

                with st.container(border=True):
                    st.markdown(normalize_latex(preview_row["question_text"]))
                for idx, opt in enumerate(parse_options(preview_row["options"])):
                    st.markdown(f"**{chr(65 + idx)}.** {normalize_latex(opt, inline_only=True)}")
                st.caption(f"Correct Answer: **{preview_row['correct_answer']}**")

    with tab2:
        st.write("### ⚙️ Adjust Exam Parameters")
        new_time = st.number_input(
            "Time Limit (Minutes)", min_value=1, max_value=180, value=time_limit_mins
        )
        new_max_q = st.number_input(
            "Max Questions per Session", min_value=1, max_value=200, value=max_questions
        )
        new_shuffle = st.checkbox(
            "Randomize Question Order per Student", value=shuffle_questions
        )
        new_bank = st.text_input(
            "Active Tab Name:",
            value=active_bank if isinstance(active_bank, str) else "Mechanic",
        )

        if st.button("💾 Save Global Settings"):
            new_settings = pd.DataFrame(
                [
                    {"Setting": "Time Limit", "Value": new_time},
                    {"Setting": "Active Bank", "Value": new_bank.strip()},
                    {"Setting": "Max Questions", "Value": new_max_q},
                    {"Setting": "Shuffle Questions", "Value": "TRUE" if new_shuffle else "FALSE"},
                ]
            )
            try:
                upsert_worksheet_df("Settings", new_settings, allow_overwrite=True)
                st.cache_data.clear()
                st.success(
                    f"✅ Settings saved! Active Bank: '{new_bank.strip()}', "
                    f"Time Limit: {new_time} mins, Max Questions: {new_max_q}, "
                    f"Shuffle: {'On' if new_shuffle else 'Off'}."
                )
            except Exception as e:
                st.error(f"Failed to save settings: {e}")

        st.write("---")
        with st.expander("🔄 Reset a Student's Session (Retakes / Pilot Testing)"):
            reset_sid = st.text_input("Student Name / ID to reset:", key="reset_sid_input")
            clear_logs = st.checkbox(
                "Also delete their logged answers in Responses_Log for the active bank",
                value=False,
            )
            if st.button("Reset Student Progress"):
                if reset_sid.strip():
                    try:
                        rem_sess, rem_logs = delete_student_records(
                            reset_sid, str(active_bank), clear_responses=clear_logs
                        )
                        st.cache_data.clear()
                        st.success(
                            f"Reset complete for '{reset_sid.strip()}' on '{active_bank}': "
                            f"removed {rem_sess} session record(s) and {rem_logs} response row(s)."
                        )
                    except Exception as e:
                        st.error(f"Failed to reset student session: {e}")
                else:
                    st.warning("Enter a Student ID first.")

    with tab3:
        st.write("### Bulk Import Questions")
        template_csv = (
            "Question_id,Question,Image_url (if required) Start with http:// or https://,"
            "Correct_answer,Initial difficulty score,Option 1,Option 2,Option 3,Option 4\n"
            'Sample,"Delete this row. Example equation: What is the kinetic energy of mass $m$ at speed $v$?",,A,2,'
            '"$\\frac{1}{2}mv^2$","$mv^2$","$\\frac{1}{2}mv$","$2mv^2$"'
        )
        st.download_button(
            "📥 Download Blank Template",
            data=template_csv,
            file_name="question_template.csv",
            mime="text/csv",
        )

        new_tab_name = st.text_input("Name for Question Bank (e.g., 'Thermodynamics')").strip()
        allow_overwrite = st.checkbox("Overwrite tab if it already exists", value=False)
        uploaded_file = st.file_uploader("Choose completed CSV file", type=["csv"])

        if uploaded_file and new_tab_name:
            upload_df = pd.read_csv(uploaded_file)
            upload_df.columns = upload_df.columns.str.strip()
            upload_df = upload_df[
                upload_df["Question_id"].notna()
                & (upload_df["Question_id"].astype(str).str.strip() != "Sample")
            ].copy()

            if st.button("🚀 Create Question Bank"):
                with st.spinner("Uploading to Google Sheets..."):
                    try:
                        option_cols = [
                            col for col in upload_df.columns if col.startswith("Option")
                        ]

                        def combine_options(row):
                            opts = [
                                str(row[col]).strip()
                                for col in option_cols
                                if pd.notna(row[col]) and str(row[col]).strip() != ""
                            ]
                            return " | ".join(opts)

                        upload_df["options"] = upload_df.apply(combine_options, axis=1)

                        upload_df = upload_df.rename(
                            columns={
                                "Question_id": "question_id",
                                "Question": "question_text",
                                "Image_url (if required) Start with http:// or https://": "image_url",
                                "Image_url (if requried) Start with http:// or https://": "image_url",
                                "Correct_answer": "correct_answer",
                                "Initial difficulty score": "difficulty_score",
                            }
                        )

                        if "image_url" not in upload_df.columns:
                            upload_df["image_url"] = ""
                        if "difficulty_score" not in upload_df.columns:
                            upload_df["difficulty_score"] = ""

                        upload_df = upload_df[
                            [
                                "question_id",
                                "question_text",
                                "image_url",
                                "options",
                                "correct_answer",
                                "difficulty_score",
                            ]
                        ]

                        created = upsert_worksheet_df(
                            new_tab_name, upload_df, allow_overwrite=allow_overwrite
                        )
                        if created:
                            st.cache_data.clear()
                            st.success(
                                f"✅ Saved tab '{new_tab_name}' with {len(upload_df)} questions!"
                            )
                        else:
                            st.warning(
                                f"Tab '{new_tab_name}' already exists. Check 'Overwrite tab if it already exists' to replace it."
                            )
                    except Exception as e:
                        st.error(f"Bulk upload failed: {e}")

else:
    # ==========================================
    #                STUDENT QUIZ
    # ==========================================
    if df.empty:
        st.warning("The active question bank currently has no questions. Please contact your instructor.")
        st.stop()

    if "quiz_started" not in st.session_state:
        st.session_state.update(
            {
                "current_q": 0,
                "score": 0,
                "quiz_started": False,
                "quiz_questions": [],
                "answered_ids": set(),
                "quiz_start_time": None,
                "time_expired": False,
                "submitted": False,
                "q_start_time": None,
                "time_sec": 0.0,
                "student_choice": None,
                "is_correct": False,
                "ai_hint": None,
                "resume_notice": None,
            }
        )

    # Auto-resume after browser refresh if URL contains student ID for the active bank
    if not st.session_state.quiz_started:
        qp_sid = str(st.query_params.get("sid", "")).strip()
        qp_bank = str(st.query_params.get("bank", "")).strip()
        if qp_sid and qp_bank == str(active_bank).strip():
            with st.spinner("Restoring your quiz session..."):
                try:
                    start_or_resume_session(
                        student_id=qp_sid,
                        student_year="Year 1",
                        bank_df=df,
                        bank_name=str(active_bank),
                        max_q=max_questions,
                        shuffle=shuffle_questions,
                        limit_mins=time_limit_mins,
                    )
                    st.rerun()
                except Exception as e:
                    st.warning(f"Could not auto-resume session; enter your Student ID below. ({e})")

    planned_total_q = min(max_questions, len(df))

    # --- START SCREEN ---
    if not st.session_state.quiz_started:
        st.write("### Welcome to the University Physics Quiz")
        order_label = "Randomized" if shuffle_questions else "Fixed"
        st.info(
            f"📋 **Questions:** {planned_total_q} ({order_label} order) | "
            f"⏳ **Time Limit:** {time_limit_mins} minutes\n\n"
            f"💡 If your browser refreshes mid-quiz, re-entering your exact Student ID resumes your progress."
        )
        student_id = st.text_input("Student Name / ID")
        student_year = st.selectbox("Year of Study", ["Year 1", "Year 2", "Year 3+"])

        if st.button("Start / Resume Quiz", type="primary"):
            if student_id.strip():
                with st.spinner("Loading quiz session..."):
                    try:
                        start_or_resume_session(
                            student_id=student_id,
                            student_year=student_year,
                            bank_df=df,
                            bank_name=str(active_bank),
                            max_q=max_questions,
                            shuffle=shuffle_questions,
                            limit_mins=time_limit_mins,
                        )
                        st.rerun()
                    except Exception as e:
                        st.error(f"Could not start quiz session: {e}")
            else:
                st.warning("Please enter your Student ID to begin.")

    # --- ACTIVE QUESTION SCREEN ---
    else:
        session_questions = st.session_state.quiz_questions
        total_q = len(session_questions)

        if st.session_state.get("resume_notice"):
            st.info(f"🔄 {st.session_state.resume_notice}")
            st.session_state.resume_notice = None

        if not st.session_state.time_expired and st.session_state.current_q < total_q:
            # Hard enforcement check on full rerun
            if time.time() - st.session_state.quiz_start_time >= time_limit_mins * 60:
                st.session_state.time_expired = True
                st.rerun()

            render_countdown_timer(st.session_state.quiz_start_time, time_limit_mins)

            q_idx = st.session_state.current_q
            q_data = session_questions[q_idx]
            q_id_str = str(q_data.get("question_id", f"Q{q_idx + 1}")).strip()
            completed_count = len(st.session_state.answered_ids)

            st.progress(
                completed_count / total_q,
                text=f"Question {q_idx + 1} of {total_q} ({q_id_str}) — {completed_count} completed",
            )

            with st.container(border=True):
                st.markdown(normalize_latex(q_data["question_text"]))

            # Safe image rendering (ignores PLACEHOLDER URLs)
            img_url = str(q_data.get("image_url", "")).strip()
            if (
                pd.notna(q_data.get("image_url"))
                and img_url != ""
                and "PLACEHOLDER" not in img_url.upper()
            ):
                if img_url.startswith("http") or img_url.endswith((".png", ".jpg", ".jpeg")):
                    st.image(img_url)
            elif "PLACEHOLDER" in img_url.upper():
                st.caption("🖼️ *[Diagram placeholder — refer to question sheet if needed]*")

            # Format options with inline LaTeX using code keys + format_func
            raw_options = parse_options(q_data["options"])
            option_codes = [chr(65 + i) for i in range(len(raw_options))] + ["S"]
            option_display_map = {
                chr(65 + i): f"**{chr(65 + i)}.** {normalize_latex(opt, inline_only=True)}"
                for i, opt in enumerate(raw_options)
            }
            option_display_map["S"] = "**S.** Skip / Unsure (Do not guess)"

            selected_code = st.radio(
                "Select your answer:",
                options=option_codes,
                format_func=lambda code: option_display_map[code],
                index=None,
                disabled=st.session_state.submitted,
                key=f"choice_{q_idx}_{q_id_str}",
            )

            st.write("---")
            diff_rating = st.radio(
                "How difficult was this question?",
                ["1 (Easy)", "2 (Normal)", "3 (Hard)"],
                horizontal=True,
                index=None,
                disabled=st.session_state.submitted,
                key=f"diff_{q_idx}_{q_id_str}",
            )
            pilot_notes = st.text_input(
                "Optional: Flag any typo, missing constant, or unclear wording:",
                disabled=st.session_state.submitted,
                key=f"note_{q_idx}_{q_id_str}",
            )

            # --- SUBMIT LOGIC ---
            if not st.session_state.submitted:
                if st.button("Submit Answer", type="primary"):
                    if time.time() - st.session_state.quiz_start_time >= time_limit_mins * 60:
                        st.session_state.time_expired = True
                        st.rerun()

                    if q_id_str in st.session_state.answered_ids:
                        # Guard against duplicate submission
                        st.session_state.current_q = find_next_unanswered_index(
                            session_questions, st.session_state.answered_ids, start_at=q_idx + 1
                        )
                        st.rerun()

                    if selected_code and diff_rating:
                        st.session_state.time_sec = round(
                            time.time() - st.session_state.q_start_time, 1
                        )
                        student_letter = selected_code
                        correct_letter = str(q_data["correct_answer"]).strip().upper()

                        st.session_state.is_correct = student_letter == correct_letter
                        st.session_state.student_choice = student_letter
                        st.session_state.submitted = True
                        st.session_state.answered_ids.add(q_id_str)

                        if st.session_state.is_correct:
                            st.session_state.score += 1

                        # Generate AI Hint once upon wrong submission
                        if not st.session_state.is_correct and student_letter != "S":
                            with st.spinner("Generating AI hint..."):
                                plain_options = [
                                    f"{chr(65 + i)}. {opt}" for i, opt in enumerate(raw_options)
                                ]
                                chosen_text = option_display_map[student_letter]
                                prompt = (
                                    f"Question: {q_data['question_text']}\n"
                                    f"Options: {' | '.join(plain_options)}\n"
                                    f"Student chose: {chosen_text}. Correct answer: {correct_letter}.\n"
                                    f"Give a 2-sentence conceptual physics hint without revealing the full math solution. "
                                    f"Use $...$ for any inline LaTeX math."
                                )
                                try:
                                    response = client.chat.completions.create(
                                        model="openrouter/free",
                                        messages=[
                                            {
                                                "role": "system",
                                                "content": "You are a concise university physics tutor.",
                                            },
                                            {"role": "user", "content": prompt},
                                        ],
                                    )
                                    st.session_state.ai_hint = normalize_latex(
                                        response.choices[0].message.content
                                    )
                                except Exception:
                                    st.session_state.ai_hint = None

                        # Atomic row append via gspread
                        log_entry = {
                            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            "student_id": st.session_state.student_id,
                            "student_year": st.session_state.student_year,
                            "bank_name": str(active_bank),
                            "question_id": q_id_str,
                            "correct_answer": correct_letter,
                            "student_choice": student_letter,
                            "is_correct": int(st.session_state.is_correct),
                            "time_sec": st.session_state.time_sec,
                            "difficulty_rating": int(diff_rating[0]),
                            "pilot_notes": pilot_notes.strip(),
                        }

                        try:
                            append_response_row(log_entry)
                        except Exception as e:
                            st.error(f"Failed to log response to database: {e}")

                        st.rerun()
                    else:
                        st.warning("Please select both an answer and a difficulty rating.")

            # --- POST-SUBMIT REVEAL ---
            if st.session_state.submitted:
                correct_letter = str(q_data["correct_answer"]).strip().upper()
                if st.session_state.student_choice == "S":
                    st.warning(
                        f"Skipped. The correct answer was **{correct_letter}**. "
                        f"(Time: {st.session_state.time_sec}s)"
                    )
                elif st.session_state.is_correct:
                    st.success(f"Correct! (Time: {st.session_state.time_sec}s)")
                else:
                    st.error(
                        f"Incorrect. You chose **{st.session_state.student_choice}**, "
                        f"but the correct answer was **{correct_letter}**. "
                        f"(Time: {st.session_state.time_sec}s)"
                    )
                    if st.session_state.ai_hint:
                        st.info(f"🤖 **AI Tutor Hint:**\n\n{st.session_state.ai_hint}")

                if st.button("Next Question ➡️"):
                    st.session_state.current_q = find_next_unanswered_index(
                        session_questions,
                        st.session_state.answered_ids,
                        start_at=q_idx + 1,
                    )
                    st.session_state.submitted = False
                    st.session_state.ai_hint = None
                    st.session_state.q_start_time = time.time()
                    st.rerun()

        # --- END SCREEN ---
        else:
            if st.session_state.time_expired and len(st.session_state.answered_ids) < total_q:
                st.warning("⏰ **Time is up!** Your submitted answers have been recorded.")
            else:
                st.balloons()
                st.write("### Quiz Complete! 🎉")

            st.write(
                f"**Student:** {st.session_state.student_id} | "
                f"**Answered:** {len(st.session_state.answered_ids)} / {total_q} | "
                f"**Final Score:** {st.session_state.score} / {total_q}"
            )
            if st.button("Return to Start"):
                st.query_params.clear()
                st.session_state.clear()
                st.rerun()
