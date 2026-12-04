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
def get_log_worksheet():
    """Ensure Responses_Log exists with headers once per server session."""
    sh = get_gspread_spreadsheet()
    try:
        ws = sh.worksheet("Responses_Log")
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title="Responses_Log", rows=1000, cols=len(LOG_HEADERS))
        ws.append_row(LOG_HEADERS, value_input_option="USER_ENTERED")
        return ws

    if not ws.row_values(1):
        ws.append_row(LOG_HEADERS, value_input_option="USER_ENTERED")
    return ws


def append_response_row(row_dict: dict):
    """Atomically append one student response without overwriting concurrent submissions."""
    ws = get_log_worksheet()
    row_values = [row_dict.get(col, "") for col in LOG_HEADERS]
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

    # Convert \[ ... \] display math
    s = re.sub(
        r"\\\[(.*?)\\\]",
        lambda m: f"${m.group(1).strip()}$"
        if inline_only
        else f"\n\n$$\n{m.group(1).strip()}\n$$\n\n",
        s,
        flags=re.DOTALL,
    )
    # Convert \( ... \) inline math (strip inner edge spaces so KaTeX parses reliably)
    s = re.sub(r"\\\((.*?)\\\)", lambda m: f"${m.group(1).strip()}$", s, flags=re.DOTALL)

    if inline_only:
        # Flatten $$ ... $$ blocks to inline $...$ and remove line breaks for st.radio labels
        s = re.sub(r"\$\$(.*?)\$\$", lambda m: f"${m.group(1).strip()}$", s, flags=re.DOTALL)
        s = re.sub(r"\s*\n\s*", " ", s)
    else:
        # Ensure $$ ... $$ blocks sit on clean lines without colliding with surrounding text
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

    if "current_q" not in st.session_state:
        st.session_state.update(
            {
                "current_q": 0,
                "score": 0,
                "quiz_started": False,
                "quiz_questions": [],
                "quiz_start_time": None,
                "time_expired": False,
                "submitted": False,
                "q_start_time": None,
                "time_sec": 0.0,
                "student_choice": None,
                "is_correct": False,
                "ai_hint": None,
            }
        )

    planned_total_q = min(max_questions, len(df))

    # --- START SCREEN ---
    if not st.session_state.quiz_started:
        st.write("### Welcome to the University Physics Quiz")
        order_label = "Randomized" if shuffle_questions else "Fixed"
        st.info(
            f"📋 **Questions:** {planned_total_q} ({order_label} order) | "
            f"⏳ **Time Limit:** {time_limit_mins} minutes"
        )
        student_id = st.text_input("Student Name / ID")
        student_year = st.selectbox("Year of Study", ["Year 1", "Year 2", "Year 3+"])

        if st.button("Start Quiz", type="primary"):
            if student_id.strip():
                indices = list(range(len(df)))
                if shuffle_questions:
                    random.shuffle(indices)
                selected_indices = indices[:planned_total_q]

                now = time.time()
                st.session_state.student_id = student_id.strip()
                st.session_state.student_year = student_year
                st.session_state.quiz_questions = df.iloc[selected_indices].to_dict(
                    orient="records"
                )
                st.session_state.quiz_started = True
                st.session_state.quiz_start_time = now
                st.session_state.q_start_time = now
                st.session_state.time_expired = False
                st.rerun()
            else:
                st.warning("Please enter your Student ID to begin.")

    # --- ACTIVE QUESTION SCREEN ---
    else:
        session_questions = st.session_state.quiz_questions
        total_q = len(session_questions)

        if not st.session_state.time_expired and st.session_state.current_q < total_q:
            # Hard enforcement check on full rerun
            if time.time() - st.session_state.quiz_start_time >= time_limit_mins * 60:
                st.session_state.time_expired = True
                st.rerun()

            render_countdown_timer(st.session_state.quiz_start_time, time_limit_mins)

            q_idx = st.session_state.current_q
            q_data = session_questions[q_idx]
            q_id_str = str(q_data.get("question_id", f"Q{q_idx + 1}"))

            st.progress(q_idx / total_q, text=f"Question {q_idx + 1} of {total_q} ({q_id_str})")

            # Render question stem inside a clean bordered container so block $$...$$ math renders cleanly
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

                    if selected_code and diff_rating:
                        st.session_state.time_sec = round(
                            time.time() - st.session_state.q_start_time, 1
                        )
                        student_letter = selected_code
                        correct_letter = str(q_data["correct_answer"]).strip().upper()

                        st.session_state.is_correct = student_letter == correct_letter
                        st.session_state.student_choice = student_letter
                        st.session_state.submitted = True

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
                    st.session_state.current_q += 1
                    st.session_state.submitted = False
                    st.session_state.ai_hint = None
                    st.session_state.q_start_time = time.time()
                    st.rerun()

        # --- END SCREEN ---
        else:
            if st.session_state.time_expired:
                st.warning("⏰ **Time is up!** Your submitted answers have been recorded.")
            else:
                st.balloons()
                st.write("### Quiz Complete! 🎉")

            st.write(f"**Final Score:** {st.session_state.score} / {total_q}")
            if st.button("Return to Start"):
                st.session_state.clear()
                st.rerun()
