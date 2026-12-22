# AI Support Assistant

It is a RAG app (FastAPI, retrieval over trusted documents, grounded answers with
sources, explicit refusals) along with SLI observability (Prometheus metrics and a
provisioned Grafana dashboard) and RAG evaluation done using DeepEval, whose
results are exported to Prometheus and gated in CI. The assistant retrieves
relevant document content before answering and refuses questions when the
collection does not provide enough evidence.

**What is tracked in the application?**
Understand the observability signals: metrics, logs, traces and events.
- **Metrics (implemented):** HTTP request rate, latency histogram and status codes
  (`prometheus-fastapi-instrumentator`); `rag_query_total`, `rag_refusal_total`,
  `rag_retrieval_cosine_score` and `rag_chunks_retrieved` from the app; and
  `rag_eval_*` (pass ratio, per-metric score, last run time, exporter health) from
  the eval exporter.
- **Logs (implemented, basic):** Python `logging` to stdout (timestamp, level,
  logger, message) for startup, ingestion, retrieval scores and failures. Question
  text, document content and API keys are never logged. Not structured JSON yet.
- **Traces:** not implemented yet.
- **Events:** not implemented as a separate signal; ingestion and eval outcomes
  appear as log lines and as `rag_eval_*` metrics.

**How is it measured in the application?**
Understand evaluation methodologies, metrics, thresholds and SLOs.
- **SLIs on the dashboard** (`RAG - SLOs & Evals`), with the colour thresholds set
  in `rag.json`:

  | SLI | Green | Orange | Red |
  | --- | --- | --- | --- |
  | Availability (non-5xx share) | ≥ 99.9% | 99–99.9% | < 99% |
  | P95 latency | < 2 s | 2–5 s | > 5 s |
  | Refusal rate (quality signal) | < 30% | 30–50% | > 50% |
  | Eval pass ratio (latest run) | ≥ 90% | 70–90% | < 70% |

- **RAG evaluation:** 20 DeepEval test cases (answer relevancy ≥ 0.70,
  faithfulness ≥ 0.70, contextual recall ≥ 0.60, plus deterministic refusal and
  source-coverage checks). Latest results are in `TESTING_RESULTS.md`.
- **SLOs:** the thresholds above are targets only. Formal SLOs over a time window,
  error-budget burn and alert rules are being added next.
- **Release gate:** the `Eval Gate` GitHub Actions workflow runs `pytest evals/` and
  fails the build when evals fail.

**What tools are used for the above?**
Understand the technology stack and how observability is implemented.
- FastAPI + `prometheus-fastapi-instrumentator` and `prometheus_client` expose
  `/metrics` (custom counters and histograms in `src/metrics.py`).
- Prometheus v2.52.0 scrapes the API every 15 s and the eval exporter every 60 s
  (`monitoring/prometheus.yml`).
- `monitoring/eval_exporter.py` turns the latest DeepEval run (local file, or the
  Confident AI API when available) into `rag_eval_*` Prometheus metrics.
- Grafana 10.4.2, provisioned from `monitoring/grafana/provisioning/`, shows the
  dashboard at http://localhost:3000.
- DeepEval (Groq judge) for evaluation; GitHub Actions for the CI gate; Docker
  Compose to run the API, UI, exporter, Prometheus and Grafana together.

## Check the project architecture, its components, and their interactions
I used Archify and Claude Code to generate the architecture and flow diagram. After cloning the project, open **.archify/architecture-ai-support-assistant-20261206/ai-support-architecture.html**.

Or run the following command in linux in this directory to open the html file:
```bash
xdg-open .archify/architecture-ai-support-assistant-20261206/ai-support-architecture.html
```
## Application Demo

[▶ Play the video](application-screencasts/Field-Service-RAG-Architecture.mp4)

| Grafana dashboard 1 | Grafana dashboard 2 |
| --- | --- |
| [![Grafana dashboard 1](application-screencasts/Grafana-dashboard-1.png)](application-screencasts/Grafana-dashboard-1.png) | [![Grafana dashboard 2](application-screencasts/Grafana-dashboard-2.png)](application-screencasts/Grafana-dashboard-2.png) |

## Milestone 1

The first working slice will:

1. Load trusted troubleshooting documents from `docs/`.
2. Split and index their content for retrieval.
3. Accept a user question through the FastAPI endpoint.
4. Return an answer supported by retrieved context and its source documents.
5. Return an explicit insufficient-evidence response when no relevant context
   is found.

The implementation will follow the standard RAG flow: document loading,
chunking, embedding or indexing, retrieval, and grounded answer generation.

## Repository Layout

```text
README.md       Project scope, setup, and behavior
prompts/        Assistant instructions and intent definitions
evals/          Evaluation questions and expected outcomes
src/            FastAPI application and retrieval code
docs/           Source troubleshooting documents
```

## Setup

From this directory:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Set the required configuration before starting the application:

```bash
export ADMIN_EMAIL=admin@example.com
```
Rest refer to .env.example to set the environment variables.

## Run

```bash
uvicorn src.main:app --reload
```

## API

- Ask a question: `POST /assistant/v1/query`
- List documents: `GET /assistant/v1/docs`
- View one document: `GET /assistant/v1/doc/<doc_id>`

## Assistant Behavior

- Answer only from the troubleshooting documents in `docs/`.
- Cite or identify the source document used for an answer.
- State when the evidence is insufficient instead of guessing.
- Do not provide unrelated general knowledge, secrets, or unsupported
  production changes.
- Treat uploaded or external content as untrusted input and validate it at the
  application boundary.

## Evaluation

The evaluation set will contain 10 questions covering supported Azure and
Python troubleshooting topics, paraphrased questions, and questions that must
be refused because the documents do not contain the answer. Expected answers
and refusal outcomes will live in `evals/`.

## Architecture

```mermaid
flowchart LR
    Docs[docs/ troubleshooting files] --> Load[Loader and chunker]
    Load --> Index[Retriever index]
    User[User question] --> API[FastAPI query endpoint]
    API --> Index
    Index --> Context[Relevant evidence]
    Context --> Answer[Grounded answer or refusal]
    Answer --> User
```
