"""Streamlit frontend — Field-Service Voice Assistant.

Sends questions to the FastAPI backend and renders the answer with its sources.
The UI knows nothing about RAG, embeddings, or the vector store.

Voice input
-----------
Streamlit 1.33+ has a built-in `st.audio_input()` widget that records audio
directly in the browser.  The recorded bytes are POSTed to the backend's
/assistant/v1/transcribe endpoint, which calls Groq's Whisper API and returns
the transcript.  The user can review/edit the transcript before submitting.

This keeps the Groq API key on the server and makes voice a first-class input
path rather than a bolt-on feature.
"""

import hashlib
import os

import httpx
import streamlit as st

API_BASE = os.environ.get("API_BASE_URL", "http://localhost:8000")
TIMEOUT = 60   # Groq Whisper can take a few seconds for longer recordings


# ── page config ──────────────────────────────────────────────────────────────
st.set_page_config(
    page_title="Field-Service Assistant",
    page_icon="🔧",
    layout="centered",
)

st.title("🔧 Field-Service Assistant")
st.caption(
    "Describe the fault by voice or text. "
    "The assistant searches repair manuals and the technician roster."
)


# ── sidebar: document list ────────────────────────────────────────────────────
with st.sidebar:
    st.header("Loaded documents")
    try:
        resp = httpx.get(f"{API_BASE}/assistant/v1/docs", timeout=10)
        resp.raise_for_status()
        docs = resp.json()
        if docs:
            for d in docs:
                colour = {"ready": "🟢", "processing": "🟡", "failed": "🔴"}.get(
                    d["status"], "⚪"
                )
                st.write(f"{colour} **{d['file_name']}**  `v{d['version'][:6]}`")
        else:
            st.info("No documents indexed yet.")
    except Exception as exc:
        st.warning(f"Could not load document list: {exc}")
    st.divider()
    st.caption("API: " + API_BASE)


# ── chat history ─────────────────────────────────────────────────────────────
if "messages" not in st.session_state:
    st.session_state.messages = []

for msg in st.session_state.messages:
    with st.chat_message(msg["role"]):
        st.markdown(msg["content"])
        if msg.get("sources"):
            with st.expander("📄 Sources", expanded=False):
                for s in msg["sources"]:
                    st.markdown(f"**{s['file_name']}**")
                    st.caption(s["snippet"])


# ── voice input ───────────────────────────────────────────────────────────────
# st.audio_input() is available from Streamlit 1.33 onwards.
# It records from the browser microphone and returns a BytesIO object.
# The transcript goes into an editable box and is only sent on "Send".
if st.session_state.pop("clear_voice", False):
    st.session_state.pop("voice_text", None)

audio_value = st.audio_input("🎤 Speak your fault description (optional)")

if audio_value:
    audio_bytes = audio_value.getvalue()
    digest = hashlib.sha256(audio_bytes).hexdigest()
    # st.audio_input keeps its value across reruns: transcribe each recording once
    # so the user's edits are not overwritten.
    if st.session_state.get("last_audio") != digest:
        with st.spinner("Transcribing…"):
            try:
                transcript_resp = httpx.post(
                    f"{API_BASE}/assistant/v1/transcribe",
                    files={"audio": ("audio.webm", audio_bytes, "audio/webm")},
                    timeout=TIMEOUT,
                )
                transcript_resp.raise_for_status()
                st.session_state["voice_text"] = transcript_resp.json()["transcript"]
                st.session_state["last_audio"] = digest
            except Exception as exc:
                st.warning(f"Transcription failed: {exc}")

prompt = None
if "voice_text" in st.session_state:
    with st.form("voice_review"):
        edited = st.text_area("Review or edit the transcript", key="voice_text")
        if st.form_submit_button("Send"):
            prompt = edited.strip() or None
            # A widget key can't be deleted in the run that created it: clear next run.
            st.session_state["clear_voice"] = True


# ── text input ────────────────────────────────────────────────────────────────
typed = st.chat_input(
    placeholder="Describe the fault, e.g. 'Press 3 makes a grinding noise at 80 bar'",
    key="chat_input",
)
prompt = prompt or typed

if prompt:
    st.session_state.messages.append({"role": "user", "content": prompt})
    with st.chat_message("user"):
        st.markdown(prompt)

    with st.chat_message("assistant"):
        with st.spinner("Searching manuals…"):
            try:
                resp = httpx.post(
                    f"{API_BASE}/assistant/v1/query",
                    json={"question": prompt},
                    timeout=TIMEOUT,
                )
                resp.raise_for_status()
                data = resp.json()

                answer = data["answer"]
                sources = data.get("sources", [])
                sufficient = data.get("sufficient_evidence", True)

                if not sufficient:
                    st.warning(
                        "⚠️ Not enough evidence in the manuals. "
                        "Please contact a senior engineer."
                    )
                st.markdown(answer)

                if sources:
                    with st.expander("📄 Sources", expanded=False):
                        for s in sources:
                            st.markdown(f"**{s['file_name']}**")
                            st.caption(s["snippet"])

                st.session_state.messages.append(
                    {"role": "assistant", "content": answer, "sources": sources}
                )

            except httpx.HTTPStatusError as exc:
                err = f"API error {exc.response.status_code}: {exc.response.text[:200]}"
                st.error(err)
                st.session_state.messages.append({"role": "assistant", "content": err})
            except Exception as exc:
                err = f"Could not reach the API ({exc}). Is the backend running?"
                st.error(err)
                st.session_state.messages.append({"role": "assistant", "content": err})
