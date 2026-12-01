"""Streamlit frontend — Field-Service Voice Assistant.

Sends questions to the FastAPI backend and renders the answer with its sources.
The UI knows nothing about RAG, embeddings, or the vector store.
"""

import os

import httpx
import streamlit as st

API_BASE = os.environ.get("API_BASE_URL", "http://localhost:8000")
TIMEOUT = 30


# ── page config ──────────────────────────────────────────────────────────────
st.set_page_config(
    page_title="Field-Service Assistant",
    page_icon="🔧",
    layout="centered",
)

st.title("🔧 Field-Service Assistant")
st.caption(
    "Describe the fault in plain language. "
    "The assistant searches repair manuals and warranty records to diagnose the issue."
)


# ── sidebar: document list ────────────────────────────────────────────────────
with st.sidebar:
    st.header("Loaded documents")
    try:
        resp = httpx.get(f"{API_BASE}/assistant/v1/docs", timeout=TIMEOUT)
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


# ── input ─────────────────────────────────────────────────────────────────────
prompt = st.chat_input(
    "Describe the fault, e.g. 'Press 3 makes a grinding noise at 80 bar'"
)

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
                        "⚠️ Not enough evidence in the manuals to answer this question. "
                        "Please contact a senior engineer."
                    )
                st.markdown(answer)

                if sources:
                    with st.expander("📄 Sources", expanded=False):
                        for s in sources:
                            st.markdown(f"**{s['file_name']}**")
                            st.caption(s["snippet"])

                st.session_state.messages.append(
                    {
                        "role": "assistant",
                        "content": answer,
                        "sources": sources,
                    }
                )

            except httpx.HTTPStatusError as exc:
                err = f"API error {exc.response.status_code}: {exc.response.text[:200]}"
                st.error(err)
                st.session_state.messages.append({"role": "assistant", "content": err})
            except Exception as exc:
                err = f"Could not reach the API ({exc}). Is the backend running?"
                st.error(err)
                st.session_state.messages.append({"role": "assistant", "content": err})
