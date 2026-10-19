import streamlit as st
import pandas as pd
import time
from datetime import datetime
from streamlit_gsheets import GSheetsConnection
from openai import OpenAI

# --- 1. PAGE SETUP ---
st.set_page_config(page_title="HKU Physics Quiz", page_icon="⚛️", layout="wide")

# --- 2. INITIALIZE CONNECTIONS ---
conn = st.connection("gsheets", type=GSheetsConnection)
SPREADSHEET_ID = st.secrets["SPREADSHEET_ID"]

client = OpenAI(
    base_url="https://openrouter.ai/api/v1",
    api_key=st.secrets["OPENROUTER_API_KEY"]
)

# --- 3. FETCH TEACHER SETTINGS ---
try:
    settings_df = conn.read(spreadsheet=SPREADSHEET_ID, worksheet="Settings", ttl=10)
    time_limit_mins = int(settings_df.loc[settings_df['Setting'] == 'Time Limit', 'Value'].values[0])
    active_bank = str(settings_df.loc[settings_df['Setting'] == 'Active Bank', 'Value'].values[0]).strip()
except Exception:
    time_limit_mins = 30
    active_bank = 0  # Fallback to first tab if Settings tab is missing

MAX_QUESTIONS = 80  # Set to 80 so pilot students can do the full bank (or lower to 20 for exams)

# --- 4. LOAD THE ACTIVE QUESTION BANK ---
try:
    df = conn.read(spreadsheet=SPREADSHEET_ID, worksheet=active_bank, ttl=30)
    df.columns = df.columns.str.strip()
    df = df.dropna(subset=["question_id"]).reset_index(drop=True)
except Exception as e:
    st.error(f"🚨 **DATABASE ERROR:** Cannot load worksheet '{active_bank}'. Check tab name in Google Sheets.")
    st.stop()

# --- 5. SIDEBAR & APP ROUTING ---
st.title("⚛️ HKU Physics Question Bank")

with st.sidebar:
    st.write("### Teacher Portal")
    admin_user = st.text_input("Name:")
    admin_pass = st.text_input("ID:", type="password")
    is_admin = (admin_user == "ADMIN" and admin_pass == "SECRET")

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
            log_df = log_df.dropna(how='all')
            st.dataframe(log_df, use_container_width=True)

            if not log_df.empty and "question_id" in log_df.columns:
                st.write("### 📈 Question Difficulty Summary (Post-Treatment Preview)")
                log_df["is_correct_num"] = log_df["is_correct"].astype(str).str.upper().map({"TRUE": 1, "1": 1, "1.0": 1}).fillna(0)
                log_df["time_sec"] = pd.to_numeric(log_df["time_sec"], errors="coerce")
                log_df["difficulty_rating"] = pd.to_numeric(log_df["difficulty_rating"], errors="coerce")

                summary = log_df.groupby("question_id").agg(
                    Attempts=("student_id", "count"),
                    Pass_Rate=("is_correct_num", "mean"),
                    Mean_Time_s=("time_sec", "mean"),
                    Mean_Rating_1_to_3=("difficulty_rating", "mean")
                ).reset_index()
                summary["Pass_Rate"] = (summary["Pass_Rate"] * 100).round(1).astype(str) + "%"
                summary["Mean_Time_s"] = summary["Mean_Time_s"].round(1)
                summary["Mean_Rating_1_to_3"] = summary["Mean_Rating_1_to_3"].round(2)
                st.dataframe(summary, use_container_width=True)
        except Exception as e:
            st.warning(f"No responses logged yet, or 'Responses_Log' tab is missing. ({e})")

        st.write("---")
        st.write("### Active Question Database")
        st.dataframe(df, use_container_width=True)

    with tab2:
        st.write("### ⚙️ Adjust Exam Parameters")
        new_time = st.number_input("Time Limit (Minutes)", min_value=1, max_value=180, value=time_limit_mins)
        new_bank = st.text_input("Active Tab Name:", value=active_bank if isinstance(active_bank, str) else "Mechanic")

        if st.button("💾 Save Global Settings"):
            new_settings = pd.DataFrame([
                {"Setting": "Time Limit", "Value": new_time},
                {"Setting": "Active Bank", "Value": new_bank}
            ])
            conn.update(spreadsheet=SPREADSHEET_ID, worksheet="Settings", data=new_settings)
            st.cache_data.clear()
            st.success(f"✅ Settings saved! Active Bank: '{new_bank}'.")

    with tab3:
        st.write("### Bulk Import Questions")
        template_csv = (
            "Question_id,Question,Image_url (if requried) Start with http:// or https://,"
            "Correct_answer,Initial difficulty score,Option 1,Option 2,Option 3,Option 4\n"
            "Sample,Please delete this row after finished input question,,A,2,agree,disagree,partially agree,partially disagree"
        )
        st.download_button("📥 Download Blank Template", data=template_csv, file_name="question_template.csv", mime="text/csv")

        new_tab_name = st.text_input("Name for Question Bank (e.g., 'Thermodynamics')")
        uploaded_file = st.file_uploader("Choose completed CSV file", type=["csv"])

        if uploaded_file and new_tab_name:
            upload_df = pd.read_csv(uploaded_file)
            upload_df = upload_df[upload_df['Question_id'] != 'Sample']

            if st.button("🚀 Create Question Bank"):
                with st.spinner("Uploading to Google Sheets..."):
                    option_cols = [col for col in upload_df.columns if col.startswith('Option')]
                    def combine_options(row):
                        opts = [str(row[col]).strip() for col in option_cols if pd.notna(row[col])]
                        return " | ".join(opts)

                    upload_df['options'] = upload_df.apply(combine_options, axis=1)
                    upload_df = upload_df.rename(columns={
                        'Question_id': 'question_id',
                        'Question': 'question_text',
                        'Image_url (if requried) Start with http:// or https://': 'image_url',
                        'Correct_answer': 'correct_answer',
                        'Initial difficulty score': 'difficulty_score'
                    })
                    upload_df = upload_df[['question_id', 'question_text', 'image_url', 'options', 'correct_answer', 'difficulty_score']]
                    conn.update(spreadsheet=SPREADSHEET_ID, worksheet=new_tab_name, data=upload_df)
                    st.cache_data.clear()
                    st.success(f"✅ Created tab '{new_tab_name}' with {len(upload_df)} questions!")

else:
    # ==========================================
    #                STUDENT QUIZ
    # ==========================================
    if "current_q" not in st.session_state:
        st.session_state.update({
            "current_q": 0, "score": 0, "quiz_started": False,
            "submitted": False, "q_start_time": None, "time_sec": 0.0,
            "student_choice": None, "is_correct": False, "ai_hint": None
        })

    total_q = min(MAX_QUESTIONS, len(df))

    # --- START SCREEN ---
    if not st.session_state.quiz_started:
        st.write("### Welcome to the University Physics Quiz")
        student_id = st.text_input("Student Name / ID")
        student_year = st.selectbox("Year of Study", ["Year 1", "Year 2", "Year 3+"])

        if st.button("Start Quiz"):
            if student_id.strip():
                st.session_state.student_id = student_id.strip()
                st.session_state.student_year = student_year
                st.session_state.quiz_started = True
                st.session_state.q_start_time = time.time()
                st.rerun()
            else:
                st.warning("Please enter your Student ID to begin.")

    # --- ACTIVE QUESTION SCREEN ---
    elif st.session_state.current_q < total_q:
        q_idx = st.session_state.current_q
        q_data = df.iloc[q_idx]
        q_id_str = str(q_data.get('question_id', f"Q{q_idx+1}"))

        st.progress((q_idx) / total_q, text=f"Question {q_idx + 1} of {total_q} ({q_id_str})")
        st.write(f"#### {q_data['question_text']}")

        # Safe Image Rendering (Ignores PLACEHOLDER urls so app doesn't crash)
        img_url = str(q_data.get('image_url', '')).strip()
        if pd.notna(q_data.get('image_url')) and img_url != "" and "PLACEHOLDER" not in img_url.upper():
            if img_url.startswith("http") or img_url.endswith((".png", ".jpg", ".jpeg")):
                st.image(img_url)
        elif "PLACEHOLDER" in img_url.upper():
            st.caption("🖼️ *[Diagram placeholder — refer to question sheet if needed]*")

        # Format Options with A, B, C, D + Skip
        raw_opt_string = str(q_data['options'])
        raw_options = raw_opt_string.split(' | ') if ' | ' in raw_opt_string else raw_opt_string.split(',')
        labels = ['A', 'B', 'C', 'D', 'E', 'F']
        formatted_options = [f"{labels[i]}. {opt.strip()}" for i, opt in enumerate(raw_options)]
        formatted_options.append("S. Skip / Unsure (Do not guess)")

        # Unique widget keys per question prevent choices from carrying over
        user_choice = st.radio(
            "Select your answer:",
            formatted_options,
            index=None,
            disabled=st.session_state.submitted,
            key=f"choice_{q_idx}"
        )

        st.write("---")
        diff_rating = st.radio(
            "How difficult was this question?",
            ["1 (Easy)", "2 (Normal)", "3 (Hard)"],
            horizontal=True,
            index=None,
            disabled=st.session_state.submitted,
            key=f"diff_{q_idx}"
        )
        pilot_notes = st.text_input(
            "Optional: Flag any typo, missing constant, or unclear wording:",
            disabled=st.session_state.submitted,
            key=f"note_{q_idx}"
        )

        # --- SUBMIT LOGIC ---
        if not st.session_state.submitted:
            if st.button("Submit Answer", type="primary"):
                if user_choice and diff_rating:
                    st.session_state.time_sec = round(time.time() - st.session_state.q_start_time, 1)
                    student_letter = user_choice[0]
                    correct_letter = str(q_data['correct_answer']).strip().upper()

                    st.session_state.is_correct = (student_letter == correct_letter)
                    st.session_state.student_choice = student_letter
                    st.session_state.submitted = True

                    if st.session_state.is_correct:
                        st.session_state.score += 1

                    # Generate AI Hint once upon wrong submission
                    if not st.session_state.is_correct and student_letter != 'S':
                        with st.spinner("Generating AI hint..."):
                            prompt = (
                                f"Question: {q_data['question_text']}\n"
                                f"Options: {', '.join(formatted_options[:-1])}\n"
                                f"Student chose: {user_choice}. Correct answer: {correct_letter}.\n"
                                f"Give a 2-sentence conceptual physics hint without revealing the full math solution."
                            )
                            try:
                                response = client.chat.completions.create(
                                    model="openrouter/free",
                                    messages=[
                                        {"role": "system", "content": "You are a concise university physics tutor."},
                                        {"role": "user", "content": prompt}
                                    ]
                                )
                                st.session_state.ai_hint = response.choices[0].message.content
                            except Exception:
                                st.session_state.ai_hint = None

                    # Append safely to Responses_Log with ttl=0
                    log_entry = pd.DataFrame([{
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
                        "pilot_notes": pilot_notes.strip()
                    }])

                    try:
                        existing_log = conn.read(spreadsheet=SPREADSHEET_ID, worksheet="Responses_Log", ttl=0)
                        updated_log = pd.concat([existing_log.dropna(how='all'), log_entry], ignore_index=True)
                        conn.update(spreadsheet=SPREADSHEET_ID, worksheet="Responses_Log", data=updated_log)
                    except Exception as e:
                        st.error(f"Failed to log response to database: {e}")

                    st.rerun()
                else:
                    st.warning("Please select both an answer and a difficulty rating.")

        # --- POST-SUBMIT REVEAL ---
        if st.session_state.submitted:
            if st.session_state.student_choice == 'S':
                st.warning(f"Skipped. The correct answer was **{q_data['correct_answer']}**. (Time: {st.session_state.time_sec}s)")
            elif st.session_state.is_correct:
                st.success(f"Correct! (Time: {st.session_state.time_sec}s)")
            else:
                st.error(f"Incorrect. You chose {st.session_state.student_choice}, but the correct answer was **{q_data['correct_answer']}**. (Time: {st.session_state.time_sec}s)")
                if st.session_state.ai_hint:
                    st.info(f"🤖 **AI Tutor Hint:** {st.session_state.ai_hint}")

            if st.button("Next Question ➡️"):
                st.session_state.current_q += 1
                st.session_state.submitted = False
                st.session_state.ai_hint = None
                st.session_state.q_start_time = time.time()
                st.rerun()

    # --- END SCREEN ---
    else:
        st.balloons()
        st.write("### Quiz Complete! 🎉")
        st.write(f"**Final Score:** {st.session_state.score} / {total_q}")
        if st.button("Return to Start"):
            st.session_state.clear()
            st.rerun()
