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
- **Events:** alert state changes (firing / resolved) from Grafana alerting are sent
  to a webhook contact point. Ingestion and eval outcomes appear as log lines and as
  `rag_eval_*` metrics, not as a separate event stream.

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
- **SLOs** (rolling 7 days; see the table below for how each one is alerted):

  | SLO | Target | SLI | Error budget over 7 days |
  | --- | --- | --- | --- |
  | Availability | ≥ 99.9% of requests are non-5xx | `1 - 5xx rate / total request rate` | 0.1% of requests, about 10 minutes of full downtime |
  | Latency | P95 request duration < 2 s | `histogram_quantile(0.95, http_request_duration_highr_seconds_bucket)` | 5% of requests may be slower than 2 s |
  | Answer quality | Eval pass ratio ≥ 90% on the latest run | `rag_eval_pass_ratio` | Per run, not time-based |

  Refusal rate is shown as a quality signal but is not an SLO: a refusal can be the
  correct answer to an off-topic question.

  Why 7 days: Prometheus in `docker-compose.yml` keeps the default 15 days of data
  and has no persistent volume, so a 30-day window cannot be computed. The data is
  also lost when the Prometheus container is recreated.

- **Alert rules** (Grafana alerting, group `rag-slo`, evaluated every minute,
  provisioned from `monitoring/grafana/provisioning/alerting/`):

  | Alert | Fires when | For | Severity | Related SLO |
  | --- | --- | --- | --- | --- |
  | RAG API down | `up{job="rag-api"}` < 1 | 2 min | critical | Availability |
  | Availability low | availability < 99% over 5 min (about 10x the budget burn rate) | 5 min | critical | Availability |
  | P95 latency high | P95 > 2 s | 5 min | warning | Latency |
  | Eval pass ratio dropped | `rag_eval_pass_ratio` < 0.75 | immediate | warning | Answer quality |
  | Eval exporter down | `rag_eval_exporter_up` < 1 | 5 min | warning | Answer quality (no data) |
  | Evals stale | last eval run older than 14 days | immediate | warning | Answer quality (freshness) |

  Notifications go to a webhook contact point (`contact-points.yaml`) through the
  default notification policy. Files: `alert-rules.yaml`, `contact-points.yaml`,
  `policies-*.yaml`.

- **Current limits:** there is no panel yet showing 7-day SLO compliance or
  error-budget remaining. The eval-quality alert fires at 75% while the SLO target
  is 90%, so the dashboard turns orange (70–90%) before an alert is sent. The
  dashboard's green availability band is ≥ 99.9%, matching the SLO target.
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
  dashboard at http://localhost:3000 and runs the alert rules.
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

## RAG Workflow

The first working slice will:

1. Load trusted troubleshooting documents from `docs/`.
2. Split and index their content for retrieval.
3. Accept a user question through the FastAPI endpoint.
4. Return an answer supported by retrieved context and its source documents.
5. Return an explicit insufficient-evidence response when no relevant context
   is found.

The implementation will follow the standard RAG flow: document loading, chunking, embedding or indexing, retrieval, and grounded answer generation.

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

Production only (`ENVIRONMENT=production`):

- Upload a document (`.pdf`, `.md`, `.txt`): `POST /assistant/v1/doc`
  (multipart field `file`). Returns `202` with status `uploaded`; poll
  `GET /assistant/v1/doc/<doc_id>` until it is `ready` or `failed`.
- Blob-created webhook for Event Grid: `POST /events/blob`.
- Telegram bot webhook: `POST /telegram/webhook`. Users send a PDF, `.md` or
  `.txt` file to the bot, get a message when it is ready, then ask questions.
  Commands: `/docs`, `/help`. It is webhook only (no polling) and turns on when
  `TELEGRAM_BOT_TOKEN` is set. Setup: `AZURE_STEPS.md`, section 9b.

In production every request needs the headers `X-Access-Code` (the chat bot's
shared secret) and `X-User-Id` (for example `tg-123456789`). Each user only
sees and searches their own documents; nothing is shared between users. Limits
(all configurable, see `.env.example`): 5 MB per file, 200 PDF pages, 60
requests per minute and 10 uploads per hour per user, answered with `429` and
a `Retry-After` header. Scanned PDFs without text and password-protected PDFs
are rejected with a clear message.

In dev none of this applies: the app indexes `docs/` at startup, there are no
users, no access code and no limits.

## Unit tests

```bash
python -m pytest tests/ -q     # no network, no LLM, no Azure
```

The tests cover upload validation, PDF parsing, the size cap, rate limits, the
access code, event-driven indexing without duplicates, and that one user can
never list, read or get answers from another user's documents. They also check
that dev behaves as before.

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
