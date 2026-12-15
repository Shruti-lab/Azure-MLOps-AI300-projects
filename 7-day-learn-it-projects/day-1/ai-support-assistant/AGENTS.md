Goal
Build a production-ready AI Field-Service & Technician Dispatch assistant (RAG pipeline) that:

Answers questions about hydraulic press repair manuals and technician dispatch
Accepts both text and voice (Groq Whisper) input
Runs locally (dev: Groq + FastEmbed + Chroma) and on Azure (production: Azure OpenAI + Azure AI Search)
Has a Streamlit UI, FastAPI backend, Docker deployment, and DeepEval evaluations
Instructions
Architecture decisions locked in
ENVIRONMENT=dev → Groq (chat) + FastEmbed local embeddings + Chroma (local folder)
ENVIRONMENT=production → Azure OpenAI (chat + embeddings) + Azure AI Search
Azure AI Search index is created manually in the Portal — the app only validates it exists at startup, never creates or modifies it
LangChain wrappers throughout (langchain-chroma, langchain-azure-ai) — no direct SDK calls
langchain-community and langchain-classic are removed — both sunset
langchain-azure-ai (not langchain-community) for AzureSearch
providers.py is the ONLY file that knows about dev/production switch
Pydantic models for API boundary data; @dataclass for internal trusted data (per AGENTS.md)
Uvicorn binds to 127.0.0.1 locally; Docker Compose overrides to 0.0.0.0 (Docker handles isolation)
DeepEval judge uses GroqJudge (free) not OpenAI
Security rules (AGENTS.md / project rules)
Never bind to 0.0.0.0 in direct local runs
Never log question text, document contents, or secrets
Use SecretStr for API keys; always call .get_secret_value() to extract
Never hardcode secrets — use .env locally, Key Vault / App Settings on Azure
.env must stay out of git
Key config fields (.env)
ENVIRONMENT=dev
ADMIN_EMAIL=you@example.com
GROQ_API_KEY=gsk_...
GROQ_CHAT_MODEL=llama-3.3-70b-versatile
RELEVANCE_THRESHOLD=0.6
# LLM_JUDGE_MODEL referenced in custom_metrics.py — must exist in config.py

⚠️ OPEN BUG: custom_metrics.py line 30 references settings.llm_judge_model but that field does not exist in src/config.py. This will crash on import of the eval suite. Fix: add llm_judge_model: str = "llama-3.3-70b-versatile" to Settings in config.py, or change custom_metrics.py to use os.environ.get("GROQ_EVAL_MODEL", "llama-3.3-70b-versatile") directly.

Discoveries
Technical
Azure AI Search @search.score for cosine = 1 / (1 + cosine_distance), range 0.333–1.0. Code converts it back to plain cosine with 2.0 - 1.0 / score so RELEVANCE_THRESHOLD means the same thing in both environments.
langchain-chroma Chroma collection config: use collection_configuration={"hnsw": {"space": "cosine"}} (not collection_metadata) for Chroma ≥ 1.0.
Chroma collection names must be 3–512 chars, [a-zA-Z0-9._-], start/end with alphanumeric.
LLMTestCase is Pydantic — cannot set arbitrary attributes after construction (raises ValueError: "LLMTestCase" object has no field "sufficient_evidence"). Must use the built-in metadata: Optional[Dict] field.
langchain-community is sunset — imports print deprecation warning; replaced by langchain-azure-ai.
filelock (already installed, v4.3.1) used for process-safe registry writes across Uvicorn workers.
FastEmbed uses passage_embed() for documents, query_embed() for queries (BGE asymmetric embeddings).
create_doc_id must include extension — guide.md and guide.txt previously produced the same ID.
Azure Search stale-version delete must loop in batches of 500 with re-search, not top=1000 (which silently truncates).
Azure AI Search index fields (Portal — do NOT auto-create from code)
Field	Type	Key	Retrievable	Filterable	Searchable	Analyzer
chunk_id	Edm.String	Yes	Yes			
content	Edm.String		Yes		Yes	en.microsoft
contentVector	Collection(Edm.Single)		No		Yes (vector)	
metadata	Edm.String		Yes			
document_id	Edm.String		Yes	Yes		
file_name	Edm.String		Yes	Yes		
blob_path	Edm.String		Yes			
version	Edm.String		Yes	Yes		
LangChain field name remapping (via env vars in providers.py): AZURESEARCH_FIELDS_ID=chunk_id, AZURESEARCH_FIELDS_CONTENT_VECTOR=contentVector.

Docs content (problem statement 1: Voice Field-Service)
hydraulic_press_repair_manual.txt — HP-3 series (Bharat Industrial), fault codes E01–E08, symptom diagnosis, maintenance schedule, spare parts, warranty
technician_roster_and_dispatch.txt — booking numbers, skills matrix, technician roster (Maharashtra/Karnataka/Gujarat), dispatch rules
Accomplished
✅ Completed
src/config.py — full Settings with dev/prod validator, SecretStr for keys, bug fix (raise was inside loop)
src/db/schema.py — QueryRequest, QueryResponse, SourceRef, DocumentInfo, StoredDocument, DocumentStatus
src/db/models.py — DocumentRecord with mark() state machine, DocumentRegistry with FileLock (process-safe), create_doc_id (includes extension), compute_version, safe_doc_path
src/providers.py — LocalEmbeddings (FastEmbed), get_embeddings(), get_chat_model() (Groq/AzureOpenAI), get_vectorstore() (Chroma/AzureSearch), _verify_search_index() (read-only startup check), similarity_search() (cosine score normalisation), delete_stale_versions() (batched loop, 500/batch)
src/retriever.py — load_document(), split_documents(), ingest_documents() with atomic rollback on failure, retrieve()
src/chain.py — LCEL chain prompt | llm | StrOutputParser, answer_question()
src/main.py — FastAPI lifespan (ingest on start), /query, /docs, /doc/{id}, /healthz, /transcribe (Groq Whisper)
src/app_ui.py — Streamlit UI with st.audio_input() voice → /transcribe → chat input pre-fill
Dockerfile.api — multi-stage, non-root user 1001, python:3.13-slim
Dockerfile.ui — multi-stage, minimal (only streamlit + httpx + pydantic)
docker-compose.yml — api + ui services, named volume for vector_store, healthcheck with 60s start_period
.dockerignore — fixed (removed docs/ exclusion so API container gets the documents)
.env.example — full reference with all variables documented
evals/golden.json — 11 cases (8 answerable + 3 refusals), grounded in both docs
evals/custom_metrics.py — GroqJudge (DeepEvalBaseLLM), RefusalMetric (deterministic)
evals/conftest.py — session fixtures, metadata dict for custom fields (Pydantic-safe)
evals/test_rag.py — 5 test groups, all .case_id references replaced with .name
⚠️

Relevant files / directories
ai-support-assistant/
├── .env                        # local secrets — NOT committed
├── .env.example                # full documented template ✅
├── .dockerignore               # fixed: docs/ no longer excluded ✅
├── .gitignore                  # vector_store/, .env already listed
├── docker-compose.yml          # ✅ written
├── Dockerfile.api              # ✅ written (python:3.13-slim, non-root)
├── Dockerfile.ui               # ✅ written (minimal)
├── requirements.txt            # ✅ includes deepeval==4.3.7, langchain-azure-ai==1.4.1
├── docs/
│   ├── hydraulic_press_repair_manual.txt   # HP-3 manual, fault codes, warranty
│   └── technician_roster_and_dispatch.txt  # roster, booking numbers, dispatch rules
├── prompts/
│   └── system_prompt-v1.txt    # has {context} and {question} placeholders
├── evals/
│   ├── golden.json             # ✅ 11 test cases
│   ├── conftest.py             # ✅ uses metadata dict (Pydantic-safe)
│   ├── custom_metrics.py       # ✅ GroqJudge + RefusalMetric; ⚠️ settings.llm_judge_model bug
│   └── test_rag.py             # ✅ 5 test groups, all .case_id → .name
└── src/
    ├── config.py               # ✅ Settings; ⚠️ missing llm_judge_model field
    ├── providers.py            # ✅ dev/prod switch, verify index, batched delete
    ├── retriever.py            # ✅ atomic ingest with rollback
    ├── chain.py                # ✅ LCEL chain
    ├── main.py                 # ✅ FastAPI + /transcribe endpoint
    ├── app_ui.py               # ✅ Streamlit + voice input
    └── db/
        ├── schema.py           # ✅ Pydantic boundary models
        └── models.py           # ✅ dataclasses + FileLock registry